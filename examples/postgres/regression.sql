/*
  A "harmless refactor" of usp_placeorder (PostgreSQL port), the kind an AI agent might write.
  It looks cleaner, but it changes how the VIP discount is rounded.
  Run it after capturing the baseline, then run: sprocguard verify usp_placeorder
      psql -h localhost -U postgres -d demoshop -f examples/postgres/regression.sql
*/

CREATE OR REPLACE PROCEDURE usp_placeorder(
    customer_id int,
    product_id  int,
    quantity    int,
    INOUT order_id int DEFAULT NULL
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_price numeric(10,2);
    v_stock int;
    v_total numeric(10,2);
BEGIN
    SELECT price, stock INTO v_price, v_stock
    FROM products
    WHERE products.product_id = usp_placeorder.product_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Product not found';
    END IF;

    IF v_stock < quantity THEN
        RAISE EXCEPTION 'Insufficient stock';
    END IF;

    -- "Simplified": one expression instead of two steps.
    v_total := ROUND(v_price * quantity
                     * CASE WHEN EXISTS (SELECT 1 FROM customers
                                         WHERE customers.customer_id = usp_placeorder.customer_id
                                           AND segment = 'VIP')
                            THEN 0.9 ELSE 1 END, 1);

    INSERT INTO orders (customer_id, order_date, total)
    VALUES (usp_placeorder.customer_id, clock_timestamp()::timestamp(0), v_total)
    RETURNING orders.order_id INTO order_id;

    UPDATE products SET stock = stock - quantity WHERE products.product_id = usp_placeorder.product_id;
    INSERT INTO auditlog (action, at) VALUES ('order', clock_timestamp()::timestamp(3));
END;
$$;
