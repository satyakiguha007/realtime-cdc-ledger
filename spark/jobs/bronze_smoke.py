from pyspark.sql import SparkSession
from pyspark.sql.functions import col

spark = (
    SparkSession.builder
    .appName("bronze_smoke")
    .config("spark.sql.extensions",
            "io.delta.sql.DeltaSparkSessionExtension")
    .config("spark.sql.catalog.spark_catalog",
            "org.apache.spark.sql.delta.catalog.DeltaCatalog")
    .getOrCreate()
)

raw = (
    spark.readStream
    .format("kafka")
    .option("kafka.bootstrap.servers", "redpanda:9092")
    .option("subscribe", "dbserver.public.smoke_test")   # your Stage 1 topic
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

query = (
    bronze.writeStream
    .format("delta")
    .option("checkpointLocation", "/data/checkpoints/bronze_smoke")
    .outputMode("append")
    .start("/data/bronze/smoke_test")
)

query.awaitTermination()