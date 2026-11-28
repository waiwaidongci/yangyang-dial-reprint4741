from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .settings import DATABASE_URL


class Base(DeclarativeBase):
    pass


engine = create_engine(DATABASE_URL, pool_pre_ping=True)
Session = sessionmaker(bind=engine, expire_on_commit=False)


if engine.dialect.name == 'sqlite':
    @event.listens_for(engine, 'connect')
    def configure_sqlite(connection, _):
        # 关闭 pysqlite 的隐式事务，事务边界完全交由 SQLAlchemy 控制。
        connection.isolation_level = None
        # WAL 允许读者与写者并发；写事务仍全局串行，保证领料扣料不超卖。
        connection.execute('PRAGMA journal_mode = WAL')
        # 遇到 RESERVED 锁时等待而不是立即报 locked，适配两班并发领料。
        connection.execute('PRAGMA busy_timeout = 15000')
        connection.execute('PRAGMA foreign_keys = ON')

    @event.listens_for(engine, 'begin')
    def begin_immediate(connection):
        # 普通读事务用延迟 BEGIN；领料服务在写入前显式升级为
        # BEGIN IMMEDIATELY（见 services.material），从而立即取 RESERVED 锁，
        # 后到班组在锁上等待，先班提交后读到的即扣减后余料。
        connection.exec_driver_sql('BEGIN')
else:
    @event.listens_for(engine, 'connect')
    def configure_foreign_keys(connection, _):
        pass


def session_scope():
    with Session() as session:
        yield session
