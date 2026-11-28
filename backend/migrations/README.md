应用启动时执行 `bootstrap.py`，为 SQLite 建立账号、台账、运行、复核以及换料库存、配方签准和领料单表。重复启动使用同一数据卷。SQLite 启用 WAL 与 15 秒忙等待，领料写事务以 `BEGIN IMMEDIATELY` 串行，避免两班并发超卖。
