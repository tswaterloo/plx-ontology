-- Business Central draft sales quote header change write class (append-only after 0067).
INSERT INTO assist.write_classes (system, operation, class, b_rule, why) VALUES
  ('bc', 'sales_quote_update', 'B', '', 'header dates and terms')
ON CONFLICT (system, operation) DO UPDATE
SET class = EXCLUDED.class, b_rule = EXCLUDED.b_rule, why = EXCLUDED.why;
