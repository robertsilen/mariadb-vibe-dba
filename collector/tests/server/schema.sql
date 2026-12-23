-- What the report has to find, and passwords the collector has to leave out: each secret
-- contains ZZPLANT, which run.py searches the collection for.
SET NAMES utf8mb4;
CREATE DATABASE shop CHARACTER SET utf8mb4;
-- The server writes the folder of this one as k@1ip@0020@0lr.
CREATE DATABASE `köp år` CHARACTER SET utf8mb4;
CREATE TABLE `köp år`.rad (id INT NOT NULL PRIMARY KEY, antal INT);
CREATE TRIGGER `köp år`.rad_bi BEFORE INSERT ON `köp år`.rad FOR EACH ROW SET NEW.antal = IFNULL(NEW.antal, 1);
USE shop;
CREATE TABLE customer (id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, name VARCHAR(80) NOT NULL,
  email VARCHAR(120), city VARCHAR(40), prefs JSON, addr INET6, note VARCHAR(100) INVISIBLE DEFAULT 'x',
  name_len INT AS (CHAR_LENGTH(name)) VIRTUAL, CHECK (CHAR_LENGTH(name) > 0),
  KEY city (city), KEY city_name (city, name), KEY email10 (email(10)), KEY email (email));
CREATE TABLE orders (id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, customer_id INT UNSIGNED NOT NULL,
  status VARCHAR(10) NOT NULL DEFAULT 'new', total DECIMAL(10,2), created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY (customer_id));
CREATE TABLE order_line (order_id BIGINT UNSIGNED NOT NULL, line SMALLINT NOT NULL, stock_id INT NOT NULL, qty INT,
  PRIMARY KEY (order_id, line));
CREATE TABLE stock (id INT NOT NULL PRIMARY KEY, name VARCHAR(50), qty INT NOT NULL) WITH SYSTEM VERSIONING;
CREATE TABLE event_log (at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3), what VARCHAR(100));
CREATE TABLE ticket (id SMALLINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, body VARCHAR(100)) AUTO_INCREMENT=62000;
CREATE TABLE old_notes (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, note TEXT, FULLTEXT (note)) ENGINE=MyISAM CHARACTER SET latin1;
CREATE TABLE article (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, title VARCHAR(200), body TEXT, FULLTEXT ft (title, body));
CREATE TABLE measured (d DATE NOT NULL, v INT, PRIMARY KEY (d, v)) PARTITION BY RANGE (YEAR(d))
  (PARTITION p2025 VALUES LESS THAN (2026), PARTITION p2026 VALUES LESS THAN MAXVALUE);
CREATE SEQUENCE invoice_no START WITH 1000;
CREATE VIEW big_orders AS SELECT * FROM orders WHERE total > 900;
CREATE TRIGGER orders_ai AFTER INSERT ON orders FOR EACH ROW INSERT INTO event_log (what) VALUES (CONCAT('order ', NEW.id));
CREATE EVENT prune_log ON SCHEDULE EVERY 2 MINUTE DO DELETE FROM shop.event_log WHERE at < NOW() - INTERVAL 1 MINUTE;
CREATE FUNCTION vat(x DECIMAL(10,2)) RETURNS DECIMAL(10,2) DETERMINISTIC RETURN x * 0.255;
INSERT INTO customer (name, email, city, prefs, addr) SELECT CONCAT('name', seq), CONCAT('c', seq, '@example.com'),
  ELT(1 + seq % 5, 'Espoo', 'Turku', 'Oulu', 'Vaasa', 'Lahti'), '{"news": true}', '::1' FROM seq_1_to_50000;
INSERT INTO stock SELECT seq, CONCAT('item', seq), 1000000 FROM seq_1_to_500;
INSERT INTO orders (customer_id, total, status) SELECT 1 + seq % 50000, seq % 1000, 'done' FROM seq_1_to_200000;
INSERT INTO order_line SELECT seq, 1, 1 + seq % 500, 2 FROM seq_1_to_200000;
INSERT INTO article (title, body) SELECT CONCAT('title ', seq), REPEAT(CONCAT('word', seq, ' text '), 40) FROM seq_1_to_5000;
INSERT INTO old_notes (note) SELECT CONCAT('note ', seq) FROM seq_1_to_1000;
INSERT INTO measured SELECT '2025-06-01' + INTERVAL seq DAY, seq FROM seq_1_to_500;
CREATE USER 'app'@'%' IDENTIFIED BY 'ZZPLANT-shared';
GRANT ALL ON *.* TO 'app'@'%';
CREATE USER 'web'@'%' IDENTIFIED BY 'ZZPLANT-shared';
GRANT SELECT, INSERT, UPDATE, DELETE ON shop.* TO 'web'@'%';
CREATE USER 'nopass'@'%';
CREATE ROLE reporting; GRANT SELECT ON shop.* TO reporting;
CREATE EVENT set_password ON SCHEDULE EVERY 1 DAY STARTS NOW() + INTERVAL 1 DAY
  DO SET PASSWORD FOR 'web'@'%' = PASSWORD('ZZPLANT-event');
-- A replica whose connection has a name, which SHOW SLAVE STATUS does not show.
CHANGE MASTER 'primary1' TO MASTER_HOST='127.0.0.9', MASTER_USER='repl', MASTER_PASSWORD='ZZPLANT-repl';
-- The account the README describes, and one that may see very little.
CREATE USER 'collector'@'localhost' IDENTIFIED BY 'ZZPLANT-collector';
GRANT SELECT, PROCESS, REPLICATION CLIENT, SLAVE MONITOR, SHOW VIEW, SHOW DATABASES
  ON *.* TO 'collector'@'localhost';
CREATE USER 'limited'@'localhost' IDENTIFIED BY 'ZZPLANT-limited';
GRANT SELECT ON shop.* TO 'limited'@'localhost';
ANALYZE TABLE customer, orders, order_line, stock;
