"""独立业务数据库（会员余额、Token 消费流水、支付订单、审计日志）。"""

from datetime import datetime, timezone
from sqlalchemy import (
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
    total_used_tokens = Column(Integer, default=0, nullable=False)
    tier_expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class TokenLedger(Base):
    __tablename__ = "token_ledgers"
    __table_args__ = (
        # 同一用户的同一 request_id 仅允许入账一次（NULL 不受限）
        Index("uq_token_ledger_user_request", "user_id", "request_id", unique=True),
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
    # usage | refund_reversal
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


class AuditLog(Base):
    """关键操作审计日志（管理员操作、订单履约/退款等），不记录任何密钥。"""

    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    actor = Column(String(64), nullable=False)
    action = Column(String(64), nullable=False, index=True)
    target = Column(String(128), nullable=True)
    detail = Column(String(1000), nullable=True)
    ip = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


# 批1（与 H1 订单字段一次设计）新增列：表 -> 列名，迁移时逐列幂等补齐
_MIGRATION_COLUMNS = {
    "payment_orders": (
        "expire_at", "closed_at", "refunded_at", "refund_reason",
        "pricing_version", "grant_tokens", "snapshot_tier", "snapshot_tier_days",
        "paid_amount_fen", "callback_count", "last_callback_at",
        "late_payment_status", "refund_amount_fen", "refund_trade_no",
    ),
    "token_ledgers": ("pricing_version", "multiplier", "entry_type", "order_no"),
}
_MODELS_BY_TABLE = {"payment_orders": PaymentOrder, "token_ledgers": TokenLedger}


def migrate_db(bind_engine=None):
    """幂等迁移：建新表、为旧表补列、历史行标 legacy。可重复执行。

    回填规则：历史订单/账本 pricing_version 置 'legacy'；快照列（grant_tokens/
    snapshot_tier/snapshot_tier_days/multiplier）无法确证，留 NULL，不按当前
    config 伪造。entry_type 历史行确证为 usage；late_payment_status/callback_count
    为 H1 预留，历史行置 none/0。
    """
    eng = bind_engine or engine
    Base.metadata.create_all(bind=eng)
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
        if "token_ledgers" in tables:
            conn.execute(text(
                "UPDATE token_ledgers SET pricing_version='legacy' "
                "WHERE pricing_version IS NULL"
            ))
            conn.execute(text(
                "UPDATE token_ledgers SET entry_type='usage' WHERE entry_type IS NULL"
            ))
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
