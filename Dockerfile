FROM apache/spark:3.4.0

USER root

# S3A (MinIO) + Delta Lake connectors. hadoop-aws and delta jars are vendored in ./jars;
# the large AWS SDK bundle is downloaded at build time (override MAVEN_REPO to use a mirror).
ARG MAVEN_REPO=https://repo1.maven.org/maven2
COPY ./jars/*.jar /opt/spark/jars/
RUN curl -fsSL -o /opt/spark/jars/aws-java-sdk-bundle-1.12.262.jar \
    ${MAVEN_REPO}/com/amazonaws/aws-java-sdk-bundle/1.12.262/aws-java-sdk-bundle-1.12.262.jar

WORKDIR /opt/spark/work-dir
COPY ./spark-scripts /opt/spark/work-dir
RUN chmod -R g+w /opt/spark/work-dir

ARG spark_uid=185
USER ${spark_uid}
