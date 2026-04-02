# E-Ink Frame Service

A Python service that runs on a home server and drives an ESP32-based e-ink picture frame. Every 24 hours it picks a random unused Spanish proverb (*refrán*), generates a piece of AI art representing it via the Poe API, uploads the result to an Immich photo library, and serves the latest image over HTTP to the ESP32.

Inspired by: https://charnley.github.io/blog/2025/04/02/e-ink-ai-esp32-local-art-gallery.html

---

## How It Works

1. A random unused refrán is picked from `refranes.txt`
2. A style-specific art prompt is built and sent to the Poe API
3. The returned image is processed for the e-ink display:
   - Resized and cropped to 960×680
   - Brightness and contrast adjusted
   - Atkinson-dithered to pure black and white
4. The processed image is saved locally and uploaded to an Immich album
5. The ESP32 polls the HTTP server for the latest image

The refrán is only marked as used after the image is safely written to disk. If generation fails, it will be retried on the next cycle.

---

## Requirements

### Python Dependencies

```
fastapi-poe
numpy
numba
requests
apscheduler
flask
pillow
```

Install with:

```bash
pip install fastapi-poe numpy numba requests apscheduler flask pillow
```

### Directory Structure

```
/opt/eink-service/
├── service.py
├── refranes.txt
├── service.log
└── data/
    ├── current.png
    ├── current.bmp
    ├── current.raw
    └── used_refranes.json
```

Create the data directory if it doesn't exist:

```bash
mkdir -p /opt/eink-service/data
```

---

## Configuration

The following constants at the top of `service.py` should be reviewed before running:

| Constant | Description |
|---|---|
| `IMMICH_URL` | Base URL of your Immich instance |
| `IMMICH_API_KEY` | Immich API key |
| `IMMICH_ALBUM_ID` | ID of the target Immich album |
| `POE_API_KEY` | Set via the `POE_API_KEY` environment variable |
| `POE_BOT` | Poe bot name used for image generation |
| `DISPLAY_WIDTH` / `DISPLAY_HEIGHT` | Target e-ink display resolution (default 960×680) |
| `SERVICE_PORT` | HTTP server port (default 8080) |
| `BRIGHTNESS` | Brightness adjustment before dithering (default 1.2) |
| `CONTRAST` | Contrast adjustment before dithering (default 1.8) |

The Poe API key must be provided as an environment variable:

```bash
export POE_API_KEY=your_key_here
```

---

## Refranes File

The service reads proverbs from `/opt/eink-service/refranes.txt`. Each line should contain one refrán. Lines starting with `#` are treated as comments and ignored.

```
# Spanish proverbs
A caballo regalado no le mires el diente
Más vale tarde que nunca
No hay mal que por bien no venga
```

If the file is missing, a small built-in fallback list is used. Once all refranes have been used, the list resets automatically and starts over.

---

## HTTP Endpoints

The service exposes the following endpoints on port 8080:

| Endpoint | Description |
|---|---|
| `GET /displays/queue.png` | Latest image from Immich (falls back to local cache) |
| `GET /image.bmp` | Latest image as BMP from local cache |
| `GET /image.raw` | Latest image as raw bytes (1 byte per pixel, grayscale) |
| `GET /health` | Service health, Immich reachability, and last update time |
| `GET /refranes` | Progress through the refranes list |

---

## Managing the Service

### Restart

```bash
systemctl restart eink-frame
```

### View Live Logs

```bash
journalctl -u eink-frame -f
```

### Other Useful Commands

```bash
# Stop the service
systemctl stop eink-frame

# Start the service
systemctl start eink-frame

# Check current status
systemctl status eink-frame

# View the last 100 log lines without following
journalctl -u eink-frame -n 100

# View logs since a specific time
journalctl -u eink-frame --since "2025-01-01 08:00:00"
```

The service also writes logs to `/opt/eink-service/service.log`.

---

## Troubleshooting

**Image generation is failing**
Check that `POE_API_KEY` is set in the service environment and that the bot name in `POE_BOT` is correct. Generation errors are logged with the full response text to help diagnose prompt or API issues.

**Immich upload is failing**
Check that `IMMICH_URL` is reachable from the server and that the API key has write permissions. The `/health` endpoint will report whether Immich is currently reachable.

**The ESP32 is not getting a new image**
The `/displays/queue.png` endpoint fetches live from Immich on every request. If Immich is unreachable it will fall back to the local cache at `data/current.png`, which may be from a previous cycle. Check `/health` to confirm Immich connectivity.

**All refranes are exhausted**
The service resets automatically and starts the list over. This is logged as an info message and is expected behaviour.

**The image looks washed out or too dark**
Adjust `BRIGHTNESS` and `CONTRAST` in `service.py` and restart the service. The next generated image will use the new values. `CONTRAST` has the larger effect on dithering quality — values between 1.5 and 2.2 are a reasonable range to experiment with.


# E-Ink Frame — Nightwing

An ESPHome-powered e-ink picture frame running on a DFRobot FireBeetle2 ESP32-S3.
The device wakes at 04:00 daily, downloads an image from a local server, updates
the display, and returns to deep sleep.

---

## Secrets

Create a `secrets.yaml` file in the same directory as `main.yaml`. This file is
not committed to version control.

    wifi_ssid: "your_wifi_network"
    wifi_password: "your_wifi_password"
    api_encryption_key: "your_generated_key"
    ota_password: "your_ota_password"

To generate an `api_encryption_key`, run:

    esphome generate-api-key

---

## Flashing

Connect the device via USB, then run:

    esphome run main.yaml

---

## Viewing Logs

If you are using a virtual environment for esptool, activate it first:

    source ~/esptool-env/bin/activate

Then grant serial port access and view logs:

    sudo chmod 666 /dev/ttyACM0 && esphome logs main.yaml

---

## Disabling Deep Sleep for Development

When deep sleep is enabled the device only stays awake for 40 seconds, which
makes it difficult to iterate quickly or monitor logs. To disable it, comment
out the `deep_sleep` block in `main.yaml`:

    # deep_sleep:
    #   id: deep_sleep_control
    #   run_duration: 40s

You also need to comment out the `deep_sleep.enter` actions in both
`on_download_finished` and `on_error`:

    on_download_finished:
      then:
        - logger.log: "Downloaded image, updating display"
        - display.page.show: page1
        - component.update: my_display
        - delay: 7s
        # - deep_sleep.enter:
        #     id: deep_sleep_control
        #     until: "${wake_up_time}"
        #     time_id: homeassistant_time

    on_error:
      then:
        - logger.log: "Error downloading image"
        - display.page.show: page2
        - component.update: my_display
        - delay: 7s
        # - deep_sleep.enter:
        #     id: deep_sleep_control
        #     until: "${wake_up_time}"
        #     time_id: homeassistant_time

Remember to re-enable deep sleep before deploying to battery.

## Manually Triggering a Cycle

Pressing the **RST** button on the device performs a full hardware reboot. The
device will immediately run through a complete cycle — connecting to WiFi,
downloading the image, updating the display, and returning to deep sleep.

This is useful when you want to test a change without waiting for the scheduled
04:00 wake time.
