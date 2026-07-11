from pyspark.sql import SparkSession

spark = (
    SparkSession.builder
    .appName("read_bronze")
    .config("spark.sql.extensions",
            "io.delta.sql.DeltaSparkSessionExtension")
    .config("spark.sql.catalog.spark_catalog",
            "org.apache.spark.sql.delta.catalog.DeltaCatalog")
    .getOrCreate()
)
spark.sparkContext.setLogLevel("WARN")

df = spark.read.format("delta").load("/data/bronze/smoke_test")

print(f"\n=== bronze row count: {df.count()} ===\n")
df.printSchema()
df.orderBy("offset").show(truncate=45)

import json

row = df.filter("offset = 1").collect()[0]
print("\n=== envelope at offset 1, in full ===\n")
print(json.dumps(json.loads(row["value"]), indent=2))