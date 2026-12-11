# Backup, restore and verification for the platform (M-37). pg_dump must match
# the server's major version, hence the postgres:16 base.
FROM postgres:16-alpine
RUN apk add --no-cache python3 py3-boto3 curl
COPY opsctl.py /usr/local/bin/opsctl.py
WORKDIR /backups
ENTRYPOINT ["python3", "/usr/local/bin/opsctl.py"]
