// Jarvis pendant: Seeed XIAO ESP32-S3 Sense (the board with the camera/microphone expansion).
//
// Microphone (PDM, 16 kHz) -> IMA ADPCM (4 bits a sample, 64 kbit/s) -> Bluetooth LE notifications -> the Jarvis
// app, which turns it into the same 5-minute audio chunks the phone records. The button bookmarks the moment.
//
// Privacy, in the firmware itself:
//  - it records only while the Jarvis app says so (the app follows your quiet hours, Pause and Stop), and
//  - the orange user LED is on the whole time it records, so people around you can see it.
// Nothing is stored on the pendant: audio exists only in the stream to your phone.
//
// Build: Arduino IDE or arduino-cli, board "XIAO_ESP32S3" (esp32 core 3.x). The CI builds it into the
// jarvis-latest release as JarvisPendant-xiao-esp32s3.bin (flash at 0x0).

#include <BLE2902.h>
#include <BLEDevice.h>
#include <BLEServer.h>
#include <ESP_I2S.h>

#define SERVICE_UUID "6a1d1000-4a5a-4b4e-9a1e-6a6172766973"
#define AUDIO_UUID "6a1d1001-4a5a-4b4e-9a1e-6a6172766973"    // notify: [seq u16][predictor i16][index u8][flags u8][160 bytes]
#define CONTROL_UUID "6a1d1002-4a5a-4b4e-9a1e-6a6172766973"  // write: '1' record, '0' stop, 'g<n>' gain 1-16
#define BUTTON_UUID "6a1d1003-4a5a-4b4e-9a1e-6a6172766973"   // notify: 1 = pressed
#define INFO_UUID "6a1d1004-4a5a-4b4e-9a1e-6a6172766973"     // read: "pendant,1,16000,adpcm"
#define STATUS_UUID "6a1d1005-4a5a-4b4e-9a1e-6a6172766973"   // notify each minute: uptime, free memory, battery, temp
// Battery voltage (optional): two 200 kOhm resistors from BAT+ to A0 to GND halve it for the ADC. -1: not wired.
#define BATTERY_PIN -1

#define LED_PIN 21       // user LED, lit when LOW
#define BUTTON_PIN D1    // a push button between D1 and GND
#define MIC_CLK 42
#define MIC_DATA 41
#define FRAME_SAMPLES 320  // 20 ms

static const int INDEX_TABLE[16] = {-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8};
static const int STEP_TABLE[89] = {
    7,     8,     9,     10,    11,    12,    13,    14,    16,    17,    19,    21,    23,    25,    28,
    31,    34,    37,    41,    45,    50,    55,    60,    66,    73,    80,    88,    97,    107,   118,
    130,   143,   157,   173,   190,   209,   230,   253,   279,   307,   337,   371,   408,   449,   494,
    544,   598,   658,   724,   796,   876,   963,   1060,  1166,  1282,  1411,  1552,  1707,  1878,  2066,
    2272,  2499,  2749,  3024,  3327,  3660,  4026,  4428,  4871,  5358,  5894,  6484,  7132,  7845,  8630,
    9493,  10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767};

I2SClass i2s;
BLECharacteristic* audioChar;
BLECharacteristic* buttonChar;
BLECharacteristic* statusChar;
volatile bool connected = false;
volatile bool recording = false;
volatile int gain = 4;
int predictor = 0, stepIndex = 0;
uint16_t seq = 0;
int16_t pcm[FRAME_SAMPLES];
uint8_t packet[6 + FRAME_SAMPLES / 2];
bool buttonWas = false;
uint32_t buttonAt = 0;

uint8_t encodeSample(int sample) {
  int step = STEP_TABLE[stepIndex];
  int diff = sample - predictor;
  uint8_t code = 0;
  if (diff < 0) {
    code = 8;
    diff = -diff;
  }
  int vpdiff = step >> 3;
  if (diff >= step) { code |= 4; diff -= step; vpdiff += step; }
  step >>= 1;
  if (diff >= step) { code |= 2; diff -= step; vpdiff += step; }
  step >>= 1;
  if (diff >= step) { code |= 1; vpdiff += step; }
  predictor += (code & 8) ? -vpdiff : vpdiff;
  if (predictor > 32767) predictor = 32767;
  if (predictor < -32768) predictor = -32768;
  stepIndex += INDEX_TABLE[code];
  if (stepIndex < 0) stepIndex = 0;
  if (stepIndex > 88) stepIndex = 88;
  return code;
}

void setRecording(bool on) {
  if (on == recording) return;
  recording = on;
  digitalWrite(LED_PIN, on ? LOW : HIGH);  // the light is the promise: on exactly while recording
  predictor = 0;
  stepIndex = 0;
}

class ServerEvents : public BLEServerCallbacks {
  void onConnect(BLEServer*) override { connected = true; }
  void onDisconnect(BLEServer*) override {
    connected = false;
    setRecording(false);  // no phone, no recording
  }
};

class ControlEvents : public BLECharacteristicCallbacks {
  void onWrite(BLECharacteristic* c) override {
    String v = String(c->getValue().c_str());
    if (v.length() == 0) return;
    if (v[0] == '1') setRecording(true);
    else if (v[0] == '0') setRecording(false);
    else if (v[0] == 'g') gain = constrain(v.substring(1).toInt(), 1, 16);
  }
};

void setup() {
  Serial.begin(115200);
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, HIGH);
  pinMode(BUTTON_PIN, INPUT_PULLUP);

  i2s.setPinsPdmRx(MIC_CLK, MIC_DATA);
  if (!i2s.begin(I2S_MODE_PDM_RX, 16000, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO)) {
    Serial.println("microphone failed to start");
  }

  BLEDevice::init("Jarvis Pendant");
  BLEDevice::setMTU(247);
  BLEServer* server = BLEDevice::createServer();
  server->setCallbacks(new ServerEvents());
  BLEService* service = server->createService(SERVICE_UUID);
  audioChar = service->createCharacteristic(AUDIO_UUID, BLECharacteristic::PROPERTY_NOTIFY);
  audioChar->addDescriptor(new BLE2902());
  buttonChar = service->createCharacteristic(BUTTON_UUID, BLECharacteristic::PROPERTY_NOTIFY);
  buttonChar->addDescriptor(new BLE2902());
  statusChar = service->createCharacteristic(STATUS_UUID, BLECharacteristic::PROPERTY_NOTIFY);
  statusChar->addDescriptor(new BLE2902());
  BLECharacteristic* control = service->createCharacteristic(
      CONTROL_UUID, BLECharacteristic::PROPERTY_WRITE | BLECharacteristic::PROPERTY_WRITE_NR);
  control->setCallbacks(new ControlEvents());
  BLECharacteristic* info = service->createCharacteristic(INFO_UUID, BLECharacteristic::PROPERTY_READ);
  info->setValue("pendant,1,16000,adpcm");
  service->start();
  BLEAdvertising* adv = BLEDevice::getAdvertising();
  adv->addServiceUUID(SERVICE_UUID);
  adv->setScanResponse(true);
  BLEDevice::startAdvertising();
  Serial.println("Jarvis Pendant ready");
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
  // The button: a press (debounced) bookmarks the last few minutes.
  bool pressed = digitalRead(BUTTON_PIN) == LOW;
  if (pressed && !buttonWas && millis() - buttonAt > 300 && connected) {
    uint8_t one = 1;
    buttonChar->setValue(&one, 1);
    buttonChar->notify();
    buttonAt = millis();
  }
  buttonWas = pressed;

  if (!connected) {
    static uint32_t lastAdv = 0;
    if (millis() - lastAdv > 2000) {
      BLEDevice::startAdvertising();
      lastAdv = millis();
    }
    delay(20);
    return;
  }
  sendStatus();
  if (!recording) {
    delay(20);
    return;
  }

  // One 20 ms frame: read, amplify, encode, send.
  size_t got = i2s.readBytes((char*)pcm, sizeof(pcm));
  if (got < sizeof(pcm)) return;
  packet[0] = seq & 0xFF;
  packet[1] = seq >> 8;
  packet[2] = predictor & 0xFF;
  packet[3] = (predictor >> 8) & 0xFF;
  packet[4] = stepIndex;
  packet[5] = 0;
  for (int i = 0; i < FRAME_SAMPLES; i += 2) {
    int a = constrain((int)pcm[i] * gain, -32768, 32767);
    int b = constrain((int)pcm[i + 1] * gain, -32768, 32767);
    packet[6 + i / 2] = encodeSample(a) | (encodeSample(b) << 4);
  }
  audioChar->setValue(packet, sizeof(packet));
  audioChar->notify();
  seq++;
}
