// Jarvis memory glasses: Seeed XIAO ESP32-S3 Sense on a glasses frame (the open omiGlass design).
//
// A photo every minute (the Jarvis app can change that) and whenever you press the button, sent over
// Bluetooth LE to the Jarvis app, which files it on your timeline so "where did I leave my keys" or "what was
// on the board" can be answered.
//
// Privacy, in the firmware itself:
//  - it takes photos only while the Jarvis app says so (quiet hours, Pause and Stop apply), and
//  - the user LED flashes at every photo, so people can see when one is taken.
// Nothing is stored on the glasses: a photo exists only until it has been sent to your phone.
//
// Build: board "XIAO_ESP32S3" with PSRAM "OPI PSRAM" (esp32 core 3.x). The CI builds it into the jarvis-latest
// release as JarvisGlasses-xiao-esp32s3.bin (flash at 0x0).

#include <BLE2902.h>
#include <BLEDevice.h>
#include <BLEServer.h>
#include "esp_camera.h"

#define SERVICE_UUID "6a1d2000-4a5a-4b4e-9a1e-6a6172766973"
#define PHOTO_UUID "6a1d2001-4a5a-4b4e-9a1e-6a6172766973"    // notify: 'P' id len | 'C' id offset data | 'E' id
#define CONTROL_UUID "6a1d2002-4a5a-4b4e-9a1e-6a6172766973"  // write: '1' on, '0' off, 'i<seconds>' interval, 's' snap
#define BUTTON_UUID "6a1d2003-4a5a-4b4e-9a1e-6a6172766973"   // notify: 1 = pressed (also takes a photo)
#define INFO_UUID "6a1d2004-4a5a-4b4e-9a1e-6a6172766973"     // read: "glasses,1,jpeg"
#define STATUS_UUID "6a1d2005-4a5a-4b4e-9a1e-6a6172766973"   // notify each minute: uptime, free memory, battery, temp
// Battery voltage (optional): two 200 kOhm resistors from BAT+ to A0 to GND halve it for the ADC. -1: not wired.
#define BATTERY_PIN -1

#define LED_PIN 21
#define BUTTON_PIN D1
#define CHUNK 230

// XIAO ESP32-S3 Sense camera pins
#define PWDN_GPIO_NUM -1
#define RESET_GPIO_NUM -1
#define XCLK_GPIO_NUM 10
#define SIOD_GPIO_NUM 40
#define SIOC_GPIO_NUM 39
#define Y9_GPIO_NUM 48
#define Y8_GPIO_NUM 11
#define Y7_GPIO_NUM 12
#define Y6_GPIO_NUM 14
#define Y5_GPIO_NUM 16
#define Y4_GPIO_NUM 18
#define Y3_GPIO_NUM 17
#define Y2_GPIO_NUM 15
#define VSYNC_GPIO_NUM 38
#define HREF_GPIO_NUM 47
#define PCLK_GPIO_NUM 13

BLECharacteristic* photoChar;
BLECharacteristic* buttonChar;
BLECharacteristic* statusChar;
volatile bool connected = false;
volatile bool enabled = false;
volatile bool snapNow = false;
volatile uint32_t intervalMs = 60000;
uint32_t lastShot = 0;
uint16_t photoId = 0;
bool buttonWas = false;
uint32_t buttonAt = 0;
bool cameraOk = false;

class ServerEvents : public BLEServerCallbacks {
  void onConnect(BLEServer*) override { connected = true; }
  void onDisconnect(BLEServer*) override {
    connected = false;
    enabled = false;
  }
};

class ControlEvents : public BLECharacteristicCallbacks {
  void onWrite(BLECharacteristic* c) override {
    String v = String(c->getValue().c_str());
    if (v.length() == 0) return;
    if (v[0] == '1') enabled = true;
    else if (v[0] == '0') enabled = false;
    else if (v[0] == 'i') intervalMs = (uint32_t)constrain(v.substring(1).toInt(), 10, 3600) * 1000;
    else if (v[0] == 's') snapNow = true;
  }
};

bool startCamera() {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM; c.pin_d1 = Y3_GPIO_NUM; c.pin_d2 = Y4_GPIO_NUM; c.pin_d3 = Y5_GPIO_NUM;
  c.pin_d4 = Y6_GPIO_NUM; c.pin_d5 = Y7_GPIO_NUM; c.pin_d6 = Y8_GPIO_NUM; c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk = XCLK_GPIO_NUM; c.pin_pclk = PCLK_GPIO_NUM; c.pin_vsync = VSYNC_GPIO_NUM; c.pin_href = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM; c.pin_sccb_scl = SIOC_GPIO_NUM; c.pin_pwdn = PWDN_GPIO_NUM; c.pin_reset = RESET_GPIO_NUM;
  c.xclk_freq_hz = 20000000;
  c.pixel_format = PIXFORMAT_JPEG;
  c.frame_size = FRAMESIZE_VGA;  // 640x480: enough to read a board or a label
  c.jpeg_quality = 12;
  c.fb_count = 1;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.grab_mode = CAMERA_GRAB_LATEST;
  return esp_camera_init(&c) == ESP_OK;
}

void notify(uint8_t* data, size_t len) {
  photoChar->setValue(data, len);
  photoChar->notify();
  delay(4);  // let the Bluetooth stack keep up
}

void sendPhoto() {
  camera_fb_t* fb = esp_camera_fb_get();
  if (!fb) return;
  digitalWrite(LED_PIN, LOW);  // the flash is the promise: every photo is visible
  photoId++;
  uint8_t head[7] = {'P', (uint8_t)(photoId & 0xFF), (uint8_t)(photoId >> 8), (uint8_t)(fb->len & 0xFF),
                     (uint8_t)((fb->len >> 8) & 0xFF), (uint8_t)((fb->len >> 16) & 0xFF), (uint8_t)(fb->len >> 24)};
  notify(head, sizeof(head));
  uint8_t buf[7 + CHUNK];
  for (size_t off = 0; off < fb->len && connected; off += CHUNK) {
    size_t n = min((size_t)CHUNK, fb->len - off);
    buf[0] = 'C';
    buf[1] = photoId & 0xFF; buf[2] = photoId >> 8;
    buf[3] = off & 0xFF; buf[4] = (off >> 8) & 0xFF; buf[5] = (off >> 16) & 0xFF; buf[6] = off >> 24;
    memcpy(buf + 7, fb->buf + off, n);
    notify(buf, 7 + n);
  }
  uint8_t tail[3] = {'E', (uint8_t)(photoId & 0xFF), (uint8_t)(photoId >> 8)};
  notify(tail, sizeof(tail));
  esp_camera_fb_return(fb);
  digitalWrite(LED_PIN, HIGH);
}

void setup() {
  Serial.begin(115200);
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, HIGH);
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  cameraOk = startCamera();
  Serial.println(cameraOk ? "camera ready" : "camera failed (PSRAM on? camera seated?)");

  BLEDevice::init("Jarvis Glasses");
  BLEDevice::setMTU(247);
  BLEServer* server = BLEDevice::createServer();
  server->setCallbacks(new ServerEvents());
  BLEService* service = server->createService(SERVICE_UUID);
  photoChar = service->createCharacteristic(PHOTO_UUID, BLECharacteristic::PROPERTY_NOTIFY);
  photoChar->addDescriptor(new BLE2902());
  buttonChar = service->createCharacteristic(BUTTON_UUID, BLECharacteristic::PROPERTY_NOTIFY);
  buttonChar->addDescriptor(new BLE2902());
  statusChar = service->createCharacteristic(STATUS_UUID, BLECharacteristic::PROPERTY_NOTIFY);
  statusChar->addDescriptor(new BLE2902());
  BLECharacteristic* control = service->createCharacteristic(
      CONTROL_UUID, BLECharacteristic::PROPERTY_WRITE | BLECharacteristic::PROPERTY_WRITE_NR);
  control->setCallbacks(new ControlEvents());
  BLECharacteristic* info = service->createCharacteristic(INFO_UUID, BLECharacteristic::PROPERTY_READ);
  info->setValue("glasses,1,jpeg");
  service->start();
  BLEAdvertising* adv = BLEDevice::getAdvertising();
  adv->addServiceUUID(SERVICE_UUID);
  adv->setScanResponse(true);
  BLEDevice::startAdvertising();
}

// Every minute while connected: how the board is doing, for the Jarvis resource monitor.
// [uptime s u32][free heap bytes u32][battery mV u16, 0 = not wired][chip temperature 0.1 C i16], little-endian.
void sendStatus() {
  static uint32_t lastStatus = 0;
  if (lastStatus != 0 && millis() - lastStatus < 60000) return;
  lastStatus = millis();
  uint32_t up = millis() / 1000, heap = ESP.getFreeHeap();
#if BATTERY_PIN >= 0
  uint16_t mv = (uint16_t)(analogReadMilliVolts(BATTERY_PIN) * 2);
#else
  uint16_t mv = 0;
#endif
  int16_t temp = (int16_t)(temperatureRead() * 10);
  uint8_t s[12] = {(uint8_t)up, (uint8_t)(up >> 8), (uint8_t)(up >> 16), (uint8_t)(up >> 24),
                   (uint8_t)heap, (uint8_t)(heap >> 8), (uint8_t)(heap >> 16), (uint8_t)(heap >> 24),
                   (uint8_t)mv, (uint8_t)(mv >> 8), (uint8_t)temp, (uint8_t)(temp >> 8)};
  statusChar->setValue(s, sizeof(s));
  statusChar->notify();
}

void loop() {
  bool pressed = digitalRead(BUTTON_PIN) == LOW;
  if (pressed && !buttonWas && millis() - buttonAt > 300 && connected) {
    uint8_t one = 1;
    buttonChar->setValue(&one, 1);
    buttonChar->notify();
    buttonAt = millis();
    if (enabled) snapNow = true;
  }
  buttonWas = pressed;

  if (!connected) {
    static uint32_t lastAdv = 0;
    if (millis() - lastAdv > 2000) {
      BLEDevice::startAdvertising();
      lastAdv = millis();
    }
    delay(50);
    return;
  }
  sendStatus();
  if (cameraOk && enabled && (snapNow || millis() - lastShot >= intervalMs)) {
    snapNow = false;
    lastShot = millis();
    sendPhoto();
  }
  delay(50);
}
