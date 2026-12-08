# Business definitions: Olist (Brazilian e-commerce marketplace, 2016-2018)

## Tables and keys
- **orders**: one row per order. Key: order_id. Status in `order_status`.
- **order_items**: one row per item in an order (each row = 1 unit; there is no quantity column).
  `order_item_id` is the item's position inside the order (1, 2, 3...), NOT a unique id.
- **order_payments**: one row per payment on an order. An order can have several rows
  (installments, vouchers, split payment types).
- **order_reviews**: customer reviews, `review_score` 1-5. Some orders have more than one review.
- **customers**: one row per ORDER's customer record.
  `customer_id` is different for every order, even for the same person.
  `customer_unique_id` identifies the real person. **To count people or repeat buyers, always use customer_unique_id.**
- **products**: category names are in Portuguese. Translate by joining
  `product_category_name_translation` on `product_category_name` and use `product_category_name_english`.
- **sellers**: marketplace sellers. Linked through order_items.seller_id.
- **geolocation**: many rows per zip prefix. Do NOT join it directly to orders or customers
  (it multiplies rows). Only use it for map or coordinate questions, aggregated per zip prefix.

## Metrics
- **Revenue** = SUM(order_items.price) over orders whose order_status = 'delivered'.
  Freight (`freight_value`) is NOT revenue. Report it separately only if asked.
- **GMV** (gross merchandise value) = SUM(order_items.price) over ALL non-canceled orders.
- **Order count** = COUNT(DISTINCT order_id). Count all statuses unless the question says "delivered" or "completed".
- **Average order value (AOV)** = revenue / number of delivered orders that have at least one item.
- **Customer (person)** = distinct customer_unique_id.
- **Repeat customer** = a customer_unique_id with more than one delivered order.
- **Delivery time (days)** = julianday(order_delivered_customer_date) - julianday(order_purchase_timestamp),
  only for delivered orders where order_delivered_customer_date IS NOT NULL.
- **Late delivery** = order_delivered_customer_date > order_estimated_delivery_date.
- **Average review score** = AVG(review_score) over order_reviews.

## order_status values
delivered, shipped, canceled, unavailable, invoiced, processing, created, approved.
Only 'delivered' counts as completed.

## Dates
- Stored as text 'YYYY-MM-DD HH:MM:SS'. Use strftime('%Y', col), strftime('%Y-%m', col).
- An order's date is `order_purchase_timestamp`.
- Data runs from late 2016 to 2018. 2016 has very few orders, and the last months of 2018 are incomplete.
  Mention this when comparing years or computing growth.

## Data quirks
- Payment totals (order_payments.payment_value) include freight. They will not equal item revenue.
- Some delivered orders have NULL delivery dates. Exclude NULLs before averaging.

## Join and aggregation rules
- Always identify the grain of the requested metric before joining tables.
- When calculating order-level metrics involving items and payments, aggregate both tables to
  one row per order before joining.
- Joining reviews to order_items can also multiply rows and bias average review scores.
- Use EXISTS when a table is needed only to filter another table.
- Never use SUM(DISTINCT price) to fix join duplication. Different items may legitimately
  have the same price.
- Use COUNT(DISTINCT order_id) when counting orders after joining one-to-many relationships.

## Default interpretation rules
- "Top products": rank by delivered merchandise revenue.
- "Best-selling products": rank by delivered units sold.
- "Top sellers": rank by delivered merchandise revenue.
- "Customers": count distinct customer_unique_id.
- "Completed orders": delivered orders only.
- "Monthly sales": delivered revenue grouped by purchase month.
- "Average delivery time": purchase-to-customer delivery duration.
- "Location": customer location unless seller location is explicitly requested.
- "Growth": percentage change compared with the preceding equivalent period.
- Explicit user requirements override these defaults.
- State important assumptions in the final answer.
- Ask for clarification when ambiguity materially changes the result and no default is defined.
