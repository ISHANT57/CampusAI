#!/bin/sh
# SeaweedFS as a single-node S3 server. The credentials come from the
# environment, written to the identity file weed reads (it has no env option).
set -e
cat > /tmp/s3.json <<JSON
{"identities": [{"name": "campusai",
  "credentials": [{"accessKey": "${S3_ACCESS_KEY}", "secretKey": "${S3_SECRET_KEY}"}],
  "actions": ["Admin", "Read", "List", "Tagging", "Write"]}]}
JSON
exec weed server -dir=/data -ip.bind=0.0.0.0 -volume.max=0 -master.volumeSizeLimitMB=1024 \
    -s3 -s3.port=8333 -s3.config=/tmp/s3.json
