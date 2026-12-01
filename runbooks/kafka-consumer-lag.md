# KafkaConsumerLagHigh

alerts: KafkaConsumerLagHigh
A consumer group is more than 200 messages behind on a topic.

## What it means
Messages come in faster than the group reads them. Either the consumer got slow, it stopped reading, or the producer writes much more than usual. In this cluster checkout writes orders to the orders topic, and accounting and fraud-detection each read them in their own group.

## Check
1. Lag per group over time: `range_query` for `sum by (group, topic) (kafka_consumer_group_lag_ratio)`. It's a number of messages, the `_ratio` is only how the name came out of OpenTelemetry. Which group falls behind, and since when.
2. How many members the group has: `kafka_consumer_group_members`. A group with 0 members has nobody reading at all.
3. The consumer's own logs: `{service_name="fraud-detection"}` for example. Look for it leaving the group, unsubscribing, errors, or long waits per message.
4. How fast the producer writes: the topic's offsets or checkout's producer spans. A jump there means more messages, not a slower consumer.
5. The consumer's pods: restarts, cpu, memory

## Usual causes
- the consumer is slow per message (a sleep, a slow dependency)
- the consumer left the group or crashed
- the producer floods the topic

## Fix
- consumer crashed or stuck: rollout_restart it
- consumer slow per message, or it left on purpose: none, the owning team has to fix it
- the producer floods: fix the producer, name it
