-- A 节点执行：为 B 的 Worker 创建最小权限 MySQL 账号
-- 用法：mysql -h127.0.0.1 -uroot -p < 分布式/A节点_创建B计算账号.sql
-- 注意：把 PASSWORD_HERE 换成强口令，并同步填写到 B 节点的 KB_DB_PASSWORD。

CREATE USER IF NOT EXISTS 'poc_worker'@'100.101.145.17' IDENTIFIED BY 'PASSWORD_HERE';

-- 订单读写：下单落库、日志
GRANT SELECT, INSERT, UPDATE ON cs.`order` TO 'poc_worker'@'100.101.145.17';
GRANT SELECT, INSERT ON cs.`operate_log` TO 'poc_worker'@'100.101.145.17';
-- 库存：建表检查、库存查询（POC 库存以 Redis 为准，MySQL 仅作种子来源）
GRANT SELECT, INSERT, UPDATE, CREATE, ALTER, INDEX ON cs.`sku_stock` TO 'poc_worker'@'100.101.145.17';
GRANT SELECT, INSERT, UPDATE, CREATE, ALTER, INDEX ON cs.`stock_reservation` TO 'poc_worker'@'100.101.145.17';
GRANT SELECT, INSERT, UPDATE, CREATE, ALTER, INDEX ON cs.`stock_reservation_item` TO 'poc_worker'@'100.101.145.17';
-- 物流表：下单链路会检查/写入
GRANT SELECT, INSERT, UPDATE, CREATE, ALTER, INDEX ON cs.`logistics` TO 'poc_worker'@'100.101.145.17';

FLUSH PRIVILEGES;

-- 验证
SHOW GRANTS FOR 'poc_worker'@'100.101.145.17';
