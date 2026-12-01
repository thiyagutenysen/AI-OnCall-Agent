# The services and who calls whom

The shop in namespace otel-demo is the OpenTelemetry demo: about twenty services that call each other over gRPC and HTTP, and talk to Kafka, Valkey and Postgres. Use this map to know where to look next. The span metrics have the truth if this page is out of date.

## Front door
frontend-proxy (Envoy) is the entry point. It sends shop traffic to frontend, images to image-provider, and serves a few tools (flag ui, jaeger, grafana). load-generator plays fake users against frontend-proxy all the time.

## Who the frontend calls
frontend (Next.js) renders the shop. For a page it calls ad (ads), recommendation (similar products), product-catalog (products), currency (prices), cart (the cart), shipping (quotes) and checkout (placing an order).

## Placing an order
checkout does the most work. For one order it calls cart (get the cart, then empty it), product-catalog (each product), currency (convert prices), shipping (a quote, then ship the order), payment (charge the card) and email (the confirmation). Then it writes the order to Kafka, topic orders.

## Behind the services
- recommendation calls product-catalog
- product-catalog reads products from Postgres (astronomy-db)
- shipping calls quote for the price
- cart keeps carts in Valkey (valkey-cart)
- accounting and fraud-detection read orders from Kafka, each in its own consumer group

## What isn't the shop
flagd and flagd-ui serve feature flags. otel-collector, prometheus, jaeger, grafana and loki are the monitoring. agent, chatbot and mcp are the shop's AI assistant.
