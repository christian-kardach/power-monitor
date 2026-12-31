// Watches the water heater's indicator light and serves its state over Wi-Fi.
// The Pi asks for /state; on-time is counted here, so a missed request loses nothing.
#include <Arduino.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <WebServer.h>
#include <WiFi.h>

#include "esp_camera.h"
#include "esp_timer.h"
#include "secrets.h"

// AI Thinker ESP32-CAM
const int FLASH_LED_PIN = 4;

const char *HOSTNAME = "heatercam";
const uint32_t SAMPLE_MS = 1000;
// Samples in a row that must agree before the state changes.
const int AGREEING_SAMPLES = 3;
const int MAX_EVENTS = 32;

struct Event {
  uint32_t seq;
  uint64_t at_ms;
  bool on;
};

WebServer server(80);
Preferences prefs;

int onAbove = 100;
int offBelow = 60;
int exposure = 300;

uint32_t bootId;
int level = -1;  // -1 until a picture has been read
bool lightOn = false;
bool known = false;
int disagreeing = 0;
int failedCaptures = 0;
uint64_t onMs = 0;
uint64_t lastSampleMs = 0;
uint32_t changes = 0;
Event events[MAX_EVENTS];

uint64_t uptimeMs() { return esp_timer_get_time() / 1000; }

void applyExposure() {
  sensor_t *sensor = esp_camera_sensor_get();
  // Automatic settings would brighten a dark picture until "off" looks "on".
  sensor->set_exposure_ctrl(sensor, 0);
  sensor->set_aec2(sensor, 0);
  sensor->set_aec_value(sensor, exposure);
  sensor->set_gain_ctrl(sensor, 0);
  sensor->set_agc_gain(sensor, 0);
  sensor->set_whitebal(sensor, 0);
  sensor->set_awb_gain(sensor, 0);
}

bool startCamera() {
  camera_config_t config = {};
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;
  config.pin_d0 = 5;
  config.pin_d1 = 18;
  config.pin_d2 = 19;
  config.pin_d3 = 21;
  config.pin_d4 = 36;
  config.pin_d5 = 39;
  config.pin_d6 = 34;
  config.pin_d7 = 35;
  config.pin_xclk = 0;
  config.pin_pclk = 22;
  config.pin_vsync = 25;
  config.pin_href = 23;
  config.pin_sccb_sda = 26;
  config.pin_sccb_scl = 27;
  config.pin_pwdn = 32;
  config.pin_reset = -1;
  config.xclk_freq_hz = 20000000;
  config.pixel_format = PIXFORMAT_GRAYSCALE;
  // Small pictures suit boards without PSRAM and are plenty for reading a light.
  config.frame_size = FRAMESIZE_QQVGA;
  config.fb_count = psramFound() ? 2 : 1;
  config.fb_location = psramFound() ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;
  config.grab_mode = psramFound() ? CAMERA_GRAB_LATEST : CAMERA_GRAB_WHEN_EMPTY;
  if (esp_camera_init(&config) != ESP_OK) return false;
  applyExposure();
  return true;
}

// Mean of the brightest 1 % of pixels, so the light need not be exactly centred.
int brightness(const camera_fb_t *frame) {
  static uint32_t histogram[256];
  memset(histogram, 0, sizeof(histogram));
  for (size_t i = 0; i < frame->len; i++) histogram[frame->buf[i]]++;
  uint32_t wanted = frame->len / 100 + 1;
  uint32_t taken = 0;
  uint64_t sum = 0;
  for (int value = 255; value >= 0 && taken < wanted; value--) {
    uint32_t n = min(histogram[value], wanted - taken);
    taken += n;
    sum += (uint64_t)n * value;
  }
  return sum / taken;
}

void addEvent(bool on) {
  changes++;
  events[(changes - 1) % MAX_EVENTS] = {changes, uptimeMs(), on};
}

void sample() {
  uint64_t now = uptimeMs();
  if (known && lightOn) onMs += now - lastSampleMs;
  lastSampleMs = now;

  camera_fb_t *frame = esp_camera_fb_get();
  if (!frame) {
    level = -1;
    known = false;
    if (++failedCaptures >= 30) ESP.restart();
    return;
  }
  failedCaptures = 0;
  level = brightness(frame);
  esp_camera_fb_return(frame);

  bool seen = lightOn ? level >= offBelow : level > onAbove;
  if (!known) {
    lightOn = level > onAbove;
    known = true;
    disagreeing = 0;
    addEvent(lightOn);
  } else if (seen == lightOn) {
    disagreeing = 0;
  } else if (++disagreeing >= AGREEING_SAMPLES) {
    lightOn = seen;
    disagreeing = 0;
    addEvent(lightOn);
  }
}

void sendState() {
  String json = "{\"boot\":" + String(bootId);
  json += ",\"on\":" + String(known ? (lightOn ? "true" : "false") : "null");
  json += ",\"level\":" + String(level < 0 ? String("null") : String(level));
  json += ",\"on_seconds\":" + String((uint32_t)(onMs / 1000));
  json += ",\"uptime_seconds\":" + String((uint32_t)(uptimeMs() / 1000));
  json += ",\"rssi\":" + String(WiFi.RSSI());
  json += ",\"psram\":" + String(psramFound() ? "true" : "false");
  json += ",\"events\":[";
  uint32_t first = changes > MAX_EVENTS ? changes - MAX_EVENTS : 0;
  for (uint32_t i = first; i < changes; i++) {
    const Event &e = events[i % MAX_EVENTS];
    if (i > first) json += ",";
    json += "{\"seq\":" + String(e.seq);
    json += ",\"ago\":" + String((uint32_t)((uptimeMs() - e.at_ms) / 1000));
    json += ",\"on\":" + String(e.on ? "true" : "false") + "}";
  }
  json += "]}";
  server.send(200, "application/json", json);
}

// Writes a little-endian number into a file header.
void put(uint8_t *at, uint32_t value, int bytes) {
  for (int i = 0; i < bytes; i++) at[i] = value >> (8 * i);
}

// A grey BMP is sent straight from the picture, as making a JPEG needs a large buffer.
void sendPhoto() {
  camera_fb_t *frame = esp_camera_fb_get();
  if (!frame) {
    server.send(503, "text/plain", "no picture");
    return;
  }
  const uint32_t headerSize = 54 + 256 * 4;
  static uint8_t header[headerSize];
  memset(header, 0, headerSize);
  header[0] = 'B';
  header[1] = 'M';
  put(header + 2, headerSize + frame->len, 4);
  put(header + 10, headerSize, 4);
  put(header + 14, 40, 4);
  put(header + 18, frame->width, 4);
  put(header + 22, -(int32_t)frame->height, 4);  // negative: top row first
  put(header + 26, 1, 2);
  put(header + 28, 8, 2);
  put(header + 34, frame->len, 4);
  for (int i = 0; i < 256; i++) memset(header + 54 + 4 * i, i, 3);

  server.sendHeader("Cache-Control", "no-store");
  server.setContentLength(headerSize + frame->len);
  server.send(200, "image/bmp", "");
  WiFiClient client = server.client();
  client.write(header, headerSize);
  for (size_t at = 0; at < frame->len && client.connected(); at += 4096) {
    client.write(frame->buf + at, min((size_t)4096, frame->len - at));
  }
  esp_camera_fb_return(frame);
}

const char PAGE[] PROGMEM = R"HTML(<!doctype html>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Water heater camera</title>
<style>body{font-family:sans-serif;background:#111;color:#eee;max-width:420px;margin:auto;padding:12px}
img{width:100%;border:1px solid #555}input{width:5em;font-size:1em}button{font-size:1em}</style>
<h2 id="state">...</h2>
<img id="photo">
<p id="detail"></p>
<form id="form">
<p>On above <input name="on_above" type="number" min="1" max="255"></p>
<p>Off below <input name="off_below" type="number" min="0" max="254"></p>
<p>Exposure <input name="exposure" type="number" min="0" max="1200"></p>
<button>Save</button> <span id="saved"></span>
</form>
<script>
const $ = id => document.getElementById(id), form = $('form');
async function refresh() {
  try {
    const s = await (await fetch('/state')).json();
    $('state').textContent = s.on === null ? 'No picture' : s.on ? 'Light ON' : 'Light off';
    $('detail').textContent = `Brightness ${s.level} of 255. On for ${s.on_seconds} s since start. Wi-Fi ${s.rssi} dBm.`;
    $('photo').src = '/photo.bmp?' + Date.now();
  } catch (e) { $('state').textContent = 'Camera not answering'; }
  setTimeout(refresh, 3000);
}
fetch('/settings').then(r => r.json()).then(s => { for (const k in s) form[k].value = s[k]; });
form.onsubmit = async e => {
  e.preventDefault();
  const r = await fetch('/settings', {method: 'POST', body: new URLSearchParams(new FormData(form))});
  $('saved').textContent = r.ok ? 'Saved' : 'Not saved: "off below" must be lower than "on above"';
};
refresh();
</script>)HTML";

void sendSettings() {
  server.send(200, "application/json",
              "{\"on_above\":" + String(onAbove) + ",\"off_below\":" + String(offBelow) +
                  ",\"exposure\":" + String(exposure) + "}");
}

void saveSettings() {
  int on = server.arg("on_above").toInt();
  int off = server.arg("off_below").toInt();
  int exp = server.arg("exposure").toInt();
  if (on < 1 || on > 255 || off < 0 || off >= on || exp < 0 || exp > 1200) {
    server.send(400, "text/plain", "bad settings");
    return;
  }
  onAbove = on;
  offBelow = off;
  exposure = exp;
  prefs.putInt("on_above", onAbove);
  prefs.putInt("off_below", offBelow);
  prefs.putInt("exposure", exposure);
  applyExposure();
  sendSettings();
}

void setup() {
  Serial.begin(115200);
  pinMode(FLASH_LED_PIN, OUTPUT);
  digitalWrite(FLASH_LED_PIN, LOW);

  prefs.begin("heatercam");
  onAbove = prefs.getInt("on_above", onAbove);
  offBelow = prefs.getInt("off_below", offBelow);
  exposure = prefs.getInt("exposure", exposure);
  bootId = esp_random() & 0x7fffffff;

  if (!startCamera()) {
    Serial.println("Camera did not start, restarting");
    delay(5000);
    ESP.restart();
  }

  WiFi.mode(WIFI_STA);
  WiFi.setHostname(HOSTNAME);
  WiFi.setAutoReconnect(true);
  WiFi.setSleep(false);  // power saving makes pictures very slow to load
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  server.on("/", HTTP_GET, [] { server.send_P(200, "text/html", PAGE); });
  server.on("/state", HTTP_GET, sendState);
  server.on("/photo.bmp", HTTP_GET, sendPhoto);
  server.on("/settings", HTTP_GET, sendSettings);
  server.on("/settings", HTTP_POST, saveSettings);
  server.begin();
  lastSampleMs = uptimeMs();
}

void loop() {
  static uint64_t nextSample = 0;
  static uint64_t lastConnected = 0;
  static bool announced = false;

  if (uptimeMs() >= nextSample) {
    nextSample = uptimeMs() + SAMPLE_MS;
    sample();
  }
  if (WiFi.status() == WL_CONNECTED) {
    lastConnected = uptimeMs();
    if (!announced) {
      announced = true;
      MDNS.begin(HOSTNAME);
      MDNS.addService("http", "tcp", 80);
      Serial.printf("Open http://%s.local or http://%s\n", HOSTNAME, WiFi.localIP().toString().c_str());
    }
  } else if (uptimeMs() - lastConnected > 60000) {
    lastConnected = uptimeMs();
    announced = false;
    WiFi.reconnect();
  }
  server.handleClient();
  delay(5);
}
