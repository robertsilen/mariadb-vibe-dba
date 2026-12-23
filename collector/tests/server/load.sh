#!/bin/bash
# A small load with a few known events, for as many seconds as the first argument says.
seconds=${1:-70}
web() { mariadb -uweb -pZZPLANT-shared shop "$@"; }

for worker in 1 2 3 4; do
  awk -v seed=$worker 'BEGIN { srand(seed); while (1) { r = rand()
      if (r < .5) printf "SELECT name, city FROM customer WHERE id = %d;\n", 1 + rand() * 50000
      else if (r < .52) printf "SELECT COUNT(*) FROM orders WHERE total = %d;\n", rand() * 999
      else if (r < .75) printf "INSERT INTO orders (customer_id, total) VALUES (%d, %d);\n", 1 + rand() * 50000, rand() * 999
      else printf "UPDATE stock SET qty = qty - 1 WHERE id = %d;\n", 50 + rand() * 450
      print "DO SLEEP(0.01);" } }' \
    | timeout "$seconds" mariadb -uweb -pZZPLANT-shared shop > /dev/null 2>&1 &
done

# A transaction left open, holding a row lock.
(echo "START TRANSACTION; UPDATE stock SET qty = qty - 5 WHERE id = 1;"
 sleep "$((seconds - 5))"; echo "ROLLBACK;") | web &

sleep 5
web -e "SELECT SLEEP(1.2)" > /dev/null
for _ in 1 2 3; do mariadb -uweb -pwrong shop -e "SELECT 1" 2> /dev/null; done
wait
