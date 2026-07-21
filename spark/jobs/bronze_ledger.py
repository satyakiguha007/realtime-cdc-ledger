from pyspark.sql import SparkSession
from pyspark.sql.functions import col

spark = (
    SparkSession.builder
    .appName("bronze_ledger")
    .config("spark.sql.extensions",
            "io.delta.sql.DeltaSparkSessionExtension")
    .config("spark.sql.catalog.spark_catalog",
            "org.apache.spark.sql.delta.catalog.DeltaCatalog")
    .getOrCreate()
)
spark.sparkContext.setLogLevel("WARN")

raw = (
    spark.readStream
    .format("kafka")
    .option("kafka.bootstrap.servers", "redpanda:9092")
    .option("subscribePattern", r"dbserver\.ledger\..*")   # all ledger topics
    .option("startingOffsets", "earliest")
    .load()
)

bronze = raw.select(
    col("key").cast("string"),
    col("value").cast("string"),
    col("topic"),
    col("partition"),
    col("offset"),
    col("timestamp"),
)

def write_per_table(batch_df, batch_id):
    # each Kafka topic → its own bronze Delta path
    topics = [r["topic"] for r in batch_df.select("topic").distinct().collect()]
    for topic in topics:
        table = topic.split(".")[-1]                        # dbserver.ledger.accounts → accounts
        slice_df = batch_df.filter(col("topic") == topic)
        (slice_df.write
         .format("delta")
         .mode("append")
         .save(f"/data/bronze/ledger/{table}"))

query = (
    bronze.writeStream
    .foreachBatch(write_per_table)
    .option("checkpointLocation", "/data/checkpoints/bronze_ledger")
    .outputMode("append")
    .start()
)

query.awaitTermination()