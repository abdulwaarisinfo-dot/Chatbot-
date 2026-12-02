# Object storage setup (status: S3Storage IMPLEMENTED and TESTED LOCALLY with an in-memory client; NOT VERIFIED against a real bucket)
Uploaded documents live in a **private** S3-compatible bucket. The app never hands out public or pre-signed URLs: downloads go through an authenticated, ownership-checked route.

## AWS S3 (any S3-compatible store works: Cloudflare R2, Backblaze B2, MinIO)
1. Create a bucket in the same region as the app. **Block all public access: ON (all four settings).** Default encryption: SSE-S3 (AES-256). Versioning: OFF unless you want it (see "deletion" below).
2. Create an IAM user with ONLY this policy (replace BUCKET), and make an access key for it:
```json
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:PutObject","s3:GetObject","s3:DeleteObject"],"Resource":"arn:aws:s3:::BUCKET/*"}]}
```
   (No ListBucket, no bucket-level permissions: the app only ever uses keys it generated.)
3. Set `STORAGE_BACKEND=s3 S3_BUCKET=… S3_REGION=… S3_ACCESS_KEY_ID=… S3_SECRET_ACCESS_KEY=… S3_SSE=AES256` (for R2/B2 also `S3_ENDPOINT`).
4. Prove it: `python tools/s3_selftest.py`. It writes, reads, deletes and confirms deletion with the real credentials, and checks an anonymous GET is refused. Expect five PASS lines. Cost: a fraction of a cent.
5. Optional lifecycle rule: abort incomplete multipart uploads after 1 day.

## Deletion is eventual (by design)
Deleting an account or file writes a tombstone in the same database transaction; maintenance then deletes the object and retries failures (alert `storage_cleanup_stalled` after 1 hour). If you enable **bucket versioning or cross-region replication, deleted objects stay recoverable for as long as you keep versions**: set a lifecycle rule that expires noncurrent versions (for example after 7 days) and say so in your privacy policy.
