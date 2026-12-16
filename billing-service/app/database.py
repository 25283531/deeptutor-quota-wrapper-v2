"""独立业务数据库（会员余额、Token 消费流水、支付订单）。"""

from datetime import datetime, timezone
from sqlalchemy import Column, DateTime, Index, Integer, String, create_engine, event, text
from sqlalchemy.orm import declarative_base, sessionmaker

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
    """支付订单表：支持幂等回调发卡，防止重复入账。"""

    __tablename__ = "payment_orders"

    order_no = Column(String(64), primary_key=True, index=True)
    user_id = Column(String(128), index=True, nullable=False)
    sku_id = Column(String(64), nullable=False)
    title = Column(String(128), nullable=False)
    amount_fen = Column(Integer, nullable=False)
    provider = Column(String(32), nullable=False)
    status = Column(String(24), default="pending", nullable=False)  # pending | paid | failed
    trade_no = Column(String(128), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    paid_at = Column(DateTime(timezone=True), nullable=True)


def init_db():
    Base.metadata.create_all(bind=engine)
    # 兼容 create_all 之前已存在的旧表：补建扣费幂等唯一索引
    if DATABASE_URL.startswith("sqlite"):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_token_ledger_user_request "
                    "ON token_ledgers (user_id, request_id)"
                )
            )
