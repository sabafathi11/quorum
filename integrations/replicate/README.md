# Optional Replicate model backends

Quorum uses the local services by default. Set `QUORUM_MODEL_BACKEND=replicate`
to send SAM point prompts, tracking, whole-video auto-annotation, and
InternVideo2 inference to your Replicate deployments or published model versions.
The local bridges translate requests and transfer files. They listen on loopback.

Whole-video SAM uploads the original source and saves the returned CVAT XML
and freeze report in Quorum's data directory. The existing auto-annotation
form and import flow still apply. Use **Force** to rerun a stream that already
has an XML result.

## Prepare and publish

1. Install Docker and [Cog 0.23.1 or newer](https://replicate.com/docs/guides/build/push-a-model),
   create two **private** model pages on Replicate, and authenticate Cog using
   `cog login`. Choose GPU hardware with enough memory for each model; the local
   SAM deployment was tested on a 24 GB GPU, while Replicate compatibility has
   yet to be verified.
2. From the repository root, stage the files (the script copies several GB into
   the gitignored `data/replicate-build` directory):

   ```sh
   python3 integrations/replicate/prepare.py sam
   python3 integrations/replicate/prepare.py internvideo
   ```

   Run either command with `--help` to select different source or weight paths.
   The InternVideo source must contain this project's compatibility patch, as
   the existing `data/models/internvideo2/source` does. Restage after changing
   source files or weights.
3. Build/test each staged context with `cog predict` and representative payloads,
   then push from its directory. Replace `YOUR_OWNER` and the model names with
   the private pages you created:

   ```sh
   cd data/replicate-build/sam
   cog push r8.im/YOUR_OWNER/quorum-sam
   cd ../internvideo
   cog push r8.im/YOUR_OWNER/quorum-internvideo
   ```

   SAM accepts the Quorum request as the `payload` JSON file, plus a `video`
   input for auto-annotation. InternVideo accepts the Quorum request as the
   `payload` JSON string. Create a deployment for each pushed version.
   [Replicate deployment setup](https://replicate.com/docs/topics/deployments/create-a-deployment/)

## Use the optional backend

In Quorum's **SAM** workspace, choose **Replicate** under **SAM backend**.
Enter the URL of a Quorum-compatible SAM deployment and your Replicate API
token. **Connect** checks deployment access before sending any media. The
token stays in this browser tab until reload. Choose **3090 server** to switch
back and use the local SAM checkpoint picker.

This choice applies to SAM previews, propagation, and auto-annotation. For
direct Replicate auto-annotation of videos over 99 MB, configure
`REPLICATE_SAM_VIDEO_BUCKET` and install `boto3` in the Quorum server's Python
environment. Auto-annotation XML is cached per deployment.

### Server-configured bridges

Set a Replicate API token in the environment of each bridge process; do not put
it in Quorum settings or commit it. In two terminals on the Quorum machine:

```sh
export REPLICATE_API_TOKEN='your-token'
export REPLICATE_SAM_DEPLOYMENT='YOUR_OWNER/YOUR_SAM_DEPLOYMENT'
python3 integrations/replicate/bridge.py sam
```

```sh
export REPLICATE_API_TOKEN='your-token'
export REPLICATE_INTERNVIDEO_DEPLOYMENT='YOUR_OWNER/YOUR_INTERNVIDEO_DEPLOYMENT'
python3 integrations/replicate/bridge.py internvideo
```

To run a published model version directly, set
`REPLICATE_SAM_MODEL_VERSION` or `REPLICATE_INTERNVIDEO_MODEL_VERSION`
to `owner/model:version_id` in place of that bridge's deployment variable.
Use the full 64-character version ID.

Choose the backend in the environment of your Quorum process before starting it.

```sh
QUORUM_MODEL_BACKEND=replicate ./run.sh
```

Set `QUORUM_MODEL_BACKEND=local` or omit it to use the existing SAM and
InternVideo URLs. In Replicate mode both models use the bridges, including
when an Actions capture has a saved local URL. Set
`QUORUM_REPLICATE_SAM_URL` or `QUORUM_REPLICATE_INTERNVIDEO_URL` if the
bridges use different ports. If Quorum runs under systemd, set the selector
in the Quorum user unit's environment and restart that unit. For loopback
URLs, both bridges must share Quorum's network namespace.

The SAM bridge must be able to read the source video paths Quorum sends and
write in its data directory. Set `REPLICATE_SAM_DATA_DIR` to Quorum's data
directory if it differs from this checkout's `data/`. Set
`REPLICATE_SAM_MEDIA_ROOT` to the directory containing your source recordings
if they live outside the data directory.

For videos over 99 MB, install `boto3` in the bridge's Python environment
and set `REPLICATE_SAM_VIDEO_BUCKET` to a private S3 bucket the bridge can
write to and sign downloads from. The bridge uploads the original video under
`quorum-replicate/` and supplies a temporary download URL to Replicate.
Set a bucket lifecycle expiration for objects under that prefix. The bridge
uses the normal AWS credential chain. [Replicate file inputs](https://replicate.com/docs/topics/predictions/input-files)

Bridge startup checks its configuration. A successful prediction verifies
that the Replicate token and selected deployment or model version work.
The bridge's `--timeout` controls how long it waits for Replicate.
