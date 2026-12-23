"""独立业务数据库（会员余额、Token 消费流水、支付订单、审计日志）。"""

from datetime import datetime, timezone
from sqlalchemy import (
    Column,
    DateTime,
    Index,
    Integer,
    String,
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


def _migrate_columns():
    """兼容旧库：为 payment_orders 补齐新增列（SQLite / PostgreSQL 通用）。"""
    insp = sa_inspect(engine)
    if "payment_orders" not in insp.get_table_names():
        return
    existing = {col["name"] for col in insp.get_columns("payment_orders")}
    new_columns = ("expire_at", "closed_at", "refunded_at", "refund_reason")
    with engine.begin() as conn:
        for name in new_columns:
            if name in existing:
                continue
            column = PaymentOrder.__table__.columns[name]
            ddl = CreateColumn(column).compile(dialect=engine.dialect)
            conn.execute(text(f"ALTER TABLE payment_orders ADD COLUMN {ddl}"))


def init_db():
    Base.metadata.create_all(bind=engine)
    _migrate_columns()
    # 兼容 create_all 之前已存在的旧表：补建扣费幂等唯一索引
    if DATABASE_URL.startswith("sqlite"):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_token_ledger_user_request "
                    "ON token_ledgers (user_id, request_id)"
                )
            )
