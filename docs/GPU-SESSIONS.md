# Finish a Quorum GPU session

Click **I’m done with GPU** in the top bar when you’ve finished using SAM or
InternVideo2. Quorum marks this tab done for each model it used. If this was the
only participating tab, the gateway stops the worker as soon as its work is
complete. When several tabs share a model, the gateway waits for the last tab
to finish. SAM and InternVideo2 make this decision independently.

The button leaves requests and jobs running. Quorum waits for this tab’s
queued and running jobs, including tracking batches and action scans, before
notifying the relevant gateway. The gateway also checks its own in-flight
requests and SAM auto jobs before it stops the worker. A later model request
automatically rejoins the session and starts the worker if it has stopped.

## Reconnecting or closing a tab

Quorum’s bearer token identifies the account in token mode. Each tab also has
a randomly generated ID in session storage, so tabs sharing an account can
finish separately. The same tab normally keeps its ID through a network drop,
a reload, or restarting the Quorum app with `run.sh`, as long as it reconnects
to the same browser origin and uses the same account and Quorum database. The
database remembers which model endpoints the tab used, including a capture’s
custom InternVideo2 endpoint. The gateway receives a derived ID and continues
using its own service authentication.

A new tab starts a separate session. If a browser crash loses the tab’s stored
ID, the old participation is cleared when the GPU worker shuts down. When a
client leaves without clicking the button, the existing idle timer can still
stop the worker after 10 minutes without model work. Connecting, browsing
captures, and checking model status leave the timer alone. Requests from older
clients and tools without a tab ID use the normal idle policy and can keep a
shared worker warm until that policy releases it.

## Running the services

The release button works with the model gateways started by
`scripts/sam-host-run.sh`, `scripts/internvideo-host-run.sh`, and the SAM Docker
Compose setup in `plugins/sam/service`. Update Quorum and restart the relevant
gateway to use the feature. For Docker SAM, rebuild the image with the same
Compose setup. Deployments that run the model server directly keep their usual
idle behavior.

`SAM_IDLE_SECONDS` and `INTERNVIDEO_IDLE_SECONDS` default to `600`. Set a value
to `0` to disable timed shutdown for that gateway. Finishing all participating
sessions can still release the worker in that configuration. If Quorum cannot
reach a gateway, clicking the button again retries the notification. If Quorum
restarts while a finish is waiting for a local job, click the button again
after reconnecting to send it from the restored tab.
