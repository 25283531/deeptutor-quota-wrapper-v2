"""独立业务数据库（会员余额、Token 消费流水、支付订单、审计日志）。"""

from datetime import datetime, timezone
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    event,
    inspect as sa_inspect,
    text,
)
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.schema import CreateColumn

from .config import DATABASE_URL

if DATABASE_URL.startswith("sqlite"):
    # timeout 缓解 SQLite 写锁竞争；连接建立后启用 WAL 与 busy_timeout
    connect_args = {"check_same_thread": False, "timeout": 30}
else:
    connect_args = {}
engine = create_engine(DATABASE_URL, connect_args=connect_args, future=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    if not DATABASE_URL.startswith("sqlite"):
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def utcnow():
    return datetime.now(timezone.utc)


class UserQuota(Base):
    __tablename__ = "user_quotas"

    user_id = Column(String(128), primary_key=True, index=True)
    tier = Column(String(32), default="free", nullable=False)
    token_balance = Column(Integer, default=50_000, nullable=False)
    # H-2 退款欠账：全额退款时已消耗、无法从余额回收的部分记 debt_tokens，
    # 后续发放（履约/管理员发放）先抵扣 debt 再入余额；管理员可豁免（审计）
    debt_tokens = Column(Integer, default=0, server_default="0", nullable=False)
    total_used_tokens = Column(Integer, default=0, nullable=False)
    tier_expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class TokenLedger(Base):
    __tablename__ = "token_ledgers"
    __table_args__ = (
        # 同一用户的同一 request_id 仅允许入账一次（NULL 不受限）
        Index("uq_token_ledger_user_request", "user_id", "request_id", unique=True),
        # M-8：用户流水/对账查询索引（PG/SQLite 通用）
        Index("ix_token_ledger_user_created", "user_id", "created_at"),
        Index("ix_token_ledger_entry_created", "entry_type", "created_at"),
        # 批3 用量统计：按模型/功能聚合复用复合索引
        Index("ix_token_ledger_entry_model_created",
              "entry_type", "model", "created_at"),
        Index("ix_token_ledger_entry_feature_created",
              "entry_type", "feature", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(128), index=True, nullable=False)
    model = Column(String(128), nullable=False)
    prompt_tokens = Column(Integer, default=0, nullable=False)
    completion_tokens = Column(Integer, default=0, nullable=False)
    total_tokens = Column(Integer, default=0, nullable=False)
    weighted_tokens = Column(Integer, default=0, nullable=False)
    request_id = Column(String(128), nullable=True)
    # 批1 快照：扣费时价格版本与模型倍率；历史行迁移后 pricing_version='legacy'、倍率 NULL（不伪造）
    pricing_version = Column(String(32), nullable=True, index=True)
    multiplier = Column(Float, nullable=True)
    # 批2 功能快照：功能标签/功能倍率/最低消费命中；历史行 NULL 不伪造
    feature = Column(String(32), nullable=True, index=True)
    feature_multiplier = Column(Float, nullable=True)
    min_charge_applied = Column(Boolean, nullable=True)
    # usage | refund_reversal | debt_accrual | debt_offset | debt_waive
    entry_type = Column(String(32), default="usage", nullable=True)
    order_no = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class PricingVersion(Base):
    """价格版本表：调价=新增版本行，旧版本保留；snapshot_json 为 SKU 与模型倍率快照。"""

    __tablename__ = "pricing_versions"

    version = Column(String(32), primary_key=True)
    effective_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    snapshot_json = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class EntitlementEvent(Base):
    """权益账本：等级发放/排队/冲销事件，当前等级由事件重放重算（见 app/entitlements.py）。"""

    __tablename__ = "entitlement_events"
    __table_args__ = (
        Index("uq_entitlement_source_key", "source_key", unique=True),
        Index("ix_entitlement_user_created", "user_id", "created_at"),
        Index("ix_entitlement_user_status", "user_id", "status"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(128), index=True, nullable=False)
    order_no = Column(String(64), nullable=True, index=True)
    # grant | deferred | refund_reversal | consume | expire | baseline | manual
    event_type = Column(String(32), nullable=False)
    tier = Column(String(32), nullable=True)
    tier_days = Column(Integer, default=0, nullable=False)
    grant_tokens = Column(Integer, default=0, nullable=False)
    pricing_version = Column(String(32), nullable=True)
    starts_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    # queued | active | expired | reversed | superseded
    status = Column(String(24), default="active", nullable=False)
    source_key = Column(String(191), nullable=True)
    detail = Column(String(500), nullable=True)
    reversed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class PaymentOrder(Base):
    """支付订单表：支持幂等回调发卡与超时关闭/退款状态机。"""

    __tablename__ = "payment_orders"
    __table_args__ = (
        # H1：渠道流水号全局唯一（空值不冲突，partial index，SQLite/PG 通用语法）
        Index(
            "uq_payment_orders_trade_no", "trade_no", unique=True,
            sqlite_where=text("trade_no IS NOT NULL AND trade_no <> ''"),
            postgresql_where=text("trade_no IS NOT NULL AND trade_no <> ''"),
        ),
        # H1：建单幂等键同用户唯一（NULL 不冲突）
        Index("uq_payment_orders_user_idem", "user_id", "idempotency_key", unique=True),
        # M-8：用户订单列表/过期扫描/对账索引
        Index("ix_payment_orders_user_created", "user_id", "created_at"),
        Index("ix_payment_orders_status_expire", "status", "expire_at"),
        Index("ix_payment_orders_created_status", "created_at", "status"),
    )

    order_no = Column(String(64), primary_key=True, index=True)
    user_id = Column(String(128), index=True, nullable=False)
    sku_id = Column(String(64), nullable=False)
    title = Column(String(128), nullable=False)
    amount_fen = Column(Integer, nullable=False)
    provider = Column(String(32), nullable=False)
    # pending | paid | failed | closed | refunded
    status = Column(String(24), default="pending", nullable=False)
    trade_no = Column(String(128), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    expire_at = Column(DateTime(timezone=True), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    refunded_at = Column(DateTime(timezone=True), nullable=True)
    refund_reason = Column(String(255), nullable=True)
    # 批1 建单快照：履约以快照为准；历史订单 pricing_version='legacy'，其余快照列 NULL（无法确证不伪造）
    pricing_version = Column(String(32), nullable=True, index=True)
    grant_tokens = Column(Integer, nullable=True)
    snapshot_tier = Column(String(32), nullable=True)
    snapshot_tier_days = Column(Integer, nullable=True)
    # H1 支付硬化预留字段（批1 只加列不实现行为：迟到付款队列/回调计数/实付与退款流水号）
    paid_amount_fen = Column(Integer, nullable=True)
    callback_count = Column(Integer, default=0, nullable=True)
    last_callback_at = Column(DateTime(timezone=True), nullable=True)
    # none | queued | accepted | rejected（H1 迟到付款处理状态，批1 恒为 none）
    late_payment_status = Column(String(24), default="none", nullable=True)
    refund_amount_fen = Column(Integer, nullable=True)
    refund_trade_no = Column(String(128), nullable=True)
    # H1 建单幂等键（客户端 Idempotency-Key）；订单 closed/failed 时释放以便复用
    idempotency_key = Column(String(128), nullable=True)


class LatePaymentCase(Base):
    """迟到付款异常队列：过期/关闭订单收到成功回调时入队，不自动履约/退款，
    管理员人工核对后二选一（按快照履约 / 渠道退款标记），目标 24 小时内处置。"""

    __tablename__ = "late_payment_cases"
    __table_args__ = (
        Index("uq_late_payment_order", "order_no", unique=True),
        Index("ix_late_payment_status_created", "status", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_no = Column(String(64), nullable=False, index=True)
    user_id = Column(String(128), nullable=False, index=True)
    provider = Column(String(32), nullable=False)
    trade_no = Column(String(128), nullable=True)
    paid_amount_fen = Column(Integer, nullable=True)
    # queued | fulfilled | refund_marked
    status = Column(String(24), default="queued", nullable=False)
    callback_count = Column(Integer, default=1, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolved_by = Column(String(64), nullable=True)
    resolution_note = Column(String(500), nullable=True)


class InternalNonce(Base):
    """内部接口防重放 nonce 共享存储（批H3）：多副本共用 DB 唯一约束，
    单进程内存缓存仅作同进程快速拒绝。expires_at 到期后可清理。"""

    __tablename__ = "internal_nonces"
    __table_args__ = (Index("ix_internal_nonce_expires", "expires_at"),)

    nonce = Column(String(128), primary_key=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class AuditLog(Base):
    """关键操作审计日志（管理员操作、订单履约/退款等），不记录任何密钥。"""

    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_actor_created", "actor", "created_at"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    actor = Column(String(64), nullable=False)
    action = Column(String(64), nullable=False, index=True)
    target = Column(String(128), nullable=True)
    detail = Column(String(1000), nullable=True)
    ip = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


class RegistrationRecord(Base):
    """批N1 注册记录：邮箱幂等、验证状态、赠送发放/过期。密码不落库。"""

    __tablename__ = "registration_records"
    __table_args__ = (
        Index("uq_registration_email", "email", unique=True),
        Index("ix_registration_status_created", "status", "created_at"),
        Index("ix_registration_bonus_granted", "bonus_granted_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(254), nullable=False, index=True)
    user_id = Column(String(128), nullable=True, index=True)
    # creating | pending_verification | active | bonus_pending | orphan | failed
    status = Column(String(32), default="pending_verification", nullable=False)
    verification_token_hash = Column(String(64), nullable=True)
    verification_expires_at = Column(DateTime(timezone=True), nullable=True)
    email_verified_at = Column(DateTime(timezone=True), nullable=True)
    bonus_tokens = Column(Integer, default=0, nullable=False)
    bonus_granted_at = Column(DateTime(timezone=True), nullable=True)
    bonus_expires_at = Column(DateTime(timezone=True), nullable=True)
    ip = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class StorageUsage(Base):
    """批N2 存储用量：目录实际占用（含向量索引）核算结果。

    over_since 为首次检出超限时间（宽限保留期起算）；超限只冻结
    新增、永不自动删数据。source=scan（扫描根实测）/report（管理员
    上报，无扫描根时）。"""

    __tablename__ = "storage_usage"
    __table_args__ = (Index("ix_storage_over_since", "over_since"),)

    user_id = Column(String(128), primary_key=True, index=True)
    used_bytes = Column(BigInteger, default=0, nullable=False)  # 5GB 超 PG int32
    file_count = Column(Integer, default=0, nullable=False)
    source = Column(String(16), default="scan", nullable=False)
    over_since = Column(DateTime(timezone=True), nullable=True)
    scanned_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class RegistrationControl(Base):
    """批N1 注册 kill switch 单行控制表（管理员/异常自动触发）。"""

    __tablename__ = "registration_control"

    id = Column(Integer, primary_key=True)
    killed = Column(Boolean, default=False, nullable=False)
    reason = Column(String(255), nullable=True)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class AdminConfigState(Base):
    """批N3 管理配置单行状态：非密钥配置 JSON + 供应商 key 密文 JSON。

    version 乐观锁防并发覆盖（保存须带 expected_version）；secrets_json
    只存密文（主密钥在服务器 .env，与 DB 分离），接口永不回显明文/尾4。
    """

    __tablename__ = "admin_config_state"

    id = Column(Integer, primary_key=True)
    version = Column(Integer, default=0, nullable=False)
    config_json = Column(Text, default="{}", nullable=False)
    secrets_json = Column(Text, default="{}", nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow,
                        onupdate=utcnow, nullable=False)


# 批1（与 H1 订单字段一次设计）新增列：表 -> 列名，迁移时逐列幂等补齐
_MIGRATION_COLUMNS = {
    "payment_orders": (
        "expire_at", "closed_at", "refunded_at", "refund_reason",
        "pricing_version", "grant_tokens", "snapshot_tier", "snapshot_tier_days",
        "paid_amount_fen", "callback_count", "last_callback_at",
        "late_payment_status", "refund_amount_fen", "refund_trade_no",
        "idempotency_key",
    ),
    "token_ledgers": ("pricing_version", "multiplier", "entry_type", "order_no",
                       "feature", "feature_multiplier", "min_charge_applied"),
    "user_quotas": ("debt_tokens",),
}
_MODELS_BY_TABLE = {
    "payment_orders": PaymentOrder,
    "token_ledgers": TokenLedger,
    "user_quotas": UserQuota,
}


def migrate_db(bind_engine=None):
    """幂等迁移：建新表、为旧表补列、历史行标 legacy。可重复执行。

    回填规则：历史订单/账本 pricing_version 置 'legacy'；快照列（grant_tokens/
    snapshot_tier/snapshot_tier_days/multiplier）无法确证，留 NULL，不按当前
    config 伪造。entry_type 历史行确证为 usage；late_payment_status/callback_count
    为 H1 预留，历史行置 none/0。
    """
    eng = bind_engine or engine
    Base.metadata.create_all(bind=eng)
    # 批N1：播种注册控制单行（kill switch + 赠送池原子锁行），幂等
    with eng.begin() as _conn:
        _exists = _conn.execute(
            text("SELECT id FROM registration_control WHERE id = 1")
        ).first()
        if _exists is None:
            _conn.execute(text(
                "INSERT INTO registration_control (id, killed, updated_at) "
                "VALUES (1, false, CURRENT_TIMESTAMP)"
            ))
    insp = sa_inspect(eng)
    tables = set(insp.get_table_names())
    with eng.begin() as conn:
        for table, columns in _MIGRATION_COLUMNS.items():
            if table not in tables:
                continue
            existing = {col["name"] for col in insp.get_columns(table)}
            model = _MODELS_BY_TABLE[table]
            for name in columns:
                if name in existing:
                    continue
                column = model.__table__.columns[name]
                ddl = CreateColumn(column).compile(dialect=eng.dialect)
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))
        if "payment_orders" in tables:
            conn.execute(text(
                "UPDATE payment_orders SET pricing_version='legacy' "
                "WHERE pricing_version IS NULL"
            ))
            conn.execute(text(
                "UPDATE payment_orders SET late_payment_status='none' "
                "WHERE late_payment_status IS NULL"
            ))
            conn.execute(text(
                "UPDATE payment_orders SET callback_count=0 WHERE callback_count IS NULL"
            ))
        if "user_quotas" in tables:
            conn.execute(text(
                "UPDATE user_quotas SET debt_tokens=0 WHERE debt_tokens IS NULL"
            ))
        if "token_ledgers" in tables:
            conn.execute(text(
                "UPDATE token_ledgers SET pricing_version='legacy' "
                "WHERE pricing_version IS NULL"
            ))
            conn.execute(text(
                "UPDATE token_ledgers SET entry_type='usage' WHERE entry_type IS NULL"
            ))
        if "payment_orders" in tables:
            # H1：空 trade_no 归一为 NULL（不参与唯一约束）
            conn.execute(text(
                "UPDATE payment_orders SET trade_no=NULL WHERE trade_no=''"
            ))
            # H1：历史重复 trade_no 去重（不丢数据）：同组保留最早一单原值，
            # 其余追加 #dup-<order_no> 后缀保留原流水号前缀可追溯，再建唯一索引
            dup_rows = conn.execute(text(
                "SELECT trade_no FROM payment_orders WHERE trade_no IS NOT NULL "
                "GROUP BY trade_no HAVING COUNT(*) > 1"
            )).fetchall()
            for (dup_trade_no,) in dup_rows:
                rows = conn.execute(text(
                    "SELECT order_no FROM payment_orders WHERE trade_no=:t "
                    "ORDER BY created_at ASC, order_no ASC"
                ), {"t": dup_trade_no}).fetchall()
                for (dup_order_no,) in rows[1:]:
                    conn.execute(text(
                        "UPDATE payment_orders SET trade_no=:v WHERE order_no=:o"
                    ), {"v": f"{dup_trade_no}#dup-{dup_order_no}"[:128], "o": dup_order_no})
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_orders_trade_no "
                "ON payment_orders (trade_no) "
                "WHERE trade_no IS NOT NULL AND trade_no <> ''"
            ))
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_orders_user_idem "
                "ON payment_orders (user_id, idempotency_key)"
            ))
        # M-8：既有库补齐查询索引（幂等，PG/SQLite 通用语法）
        for stmt in (
            "CREATE INDEX IF NOT EXISTS ix_token_ledger_user_created ON token_ledgers (user_id, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_token_ledger_entry_created ON token_ledgers (entry_type, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_token_ledger_entry_model_created ON token_ledgers (entry_type, model, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_token_ledger_entry_feature_created ON token_ledgers (entry_type, feature, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_entitlement_user_status ON entitlement_events (user_id, status)",
            "CREATE INDEX IF NOT EXISTS ix_payment_orders_user_created ON payment_orders (user_id, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_payment_orders_status_expire ON payment_orders (status, expire_at)",
            "CREATE INDEX IF NOT EXISTS ix_payment_orders_created_status ON payment_orders (created_at, status)",
            "CREATE INDEX IF NOT EXISTS ix_audit_actor_created ON audit_logs (actor, created_at)",
            "CREATE INDEX IF NOT EXISTS ix_internal_nonce_expires ON internal_nonces (expires_at)",
        ):
            table = stmt.split(" ON ")[1].split(" ")[0]
            if table in tables or table == "internal_nonces":
                conn.execute(text(stmt))
        if eng.dialect.name == "sqlite" and "token_ledgers" in tables:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_token_ledger_user_request "
                "ON token_ledgers (user_id, request_id)"
            ))


def init_db():
    migrate_db(engine)
    # 播种当前价格版本（config 与最新版本快照不一致时自动生成新版本，见 app/pricing.py）
    from sqlalchemy.orm import Session as _Session

    from .pricing import ensure_pricing_version

    with _Session(bind=engine) as session:
        ensure_pricing_version(session)
        session.commit()
