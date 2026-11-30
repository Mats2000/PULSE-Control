// PULSE glove prototype v1: XIAO nRF52840 Sense, Seeed nRF52 core.
// Button: D6 to GND, active low, with the internal pull-up enabled.
// BLE data characteristic is a 20-byte little-endian packet:
// version:u8, flags:u8 (bit 0 button, bit 1 IMU OK), sequence:u16,
// roll_cdeg:i16, pitch_cdeg:i16, accel_mg[3]:i16, gyro_deci_dps[3]:i16.
// Roll and pitch are low-pass filtered gravity-based tilt, not full 3D
// orientation; acceleration during movement affects the tilt estimate.
#include <bluefruit.h>
#include <LSM6DS3.h>
#include <Wire.h>
#include <math.h>

BLEService gloveService("b7cf0001-734f-4e32-8934-a6874ee1ba02");
BLECharacteristic gloveData("b7cf0002-734f-4e32-8934-a6874ee1ba02");
// Battery: little-endian millivolts (u16), estimated percent (u8; 255 = unavailable).
BLECharacteristic batteryData("b7cf0003-734f-4e32-8934-a6874ee1ba02");
LSM6DS3 imu(I2C_MODE, 0x6A);
constexpr uint8_t BUTTON_PIN = D6;
bool imuOK = false;
bool button = false, buttonRaw = false;
uint32_t buttonChangedAt = 0, lastSample = 0, lastPrint = 0;
uint16_t sequenceNumber = 0;
uint32_t lastBattery = 0;
float fx = 0, fy = 0, fz = 0;
bool filterReady = false;

struct __attribute__((packed)) GlovePacket {
  uint8_t version, flags;
  uint16_t sequence;
  int16_t roll, pitch;
  int16_t ax, ay, az;
  int16_t gx, gy, gz;
};
static_assert(sizeof(GlovePacket) == 20, "Unexpected packet size");

struct __attribute__((packed)) BatteryPacket {
  uint16_t millivolts;
  uint8_t percent;
};
static_assert(sizeof(BatteryPacket) == 3, "Unexpected battery packet size");

uint8_t estimateBattery(uint16_t mv) {
  // Approximate single-cell LiPo resting-voltage curve; no fuel gauge is present.
  const uint16_t volts[] = {3300, 3500, 3600, 3700, 3750, 3800, 3850, 3900, 4000, 4100, 4200};
  const uint8_t levels[] = {0, 3, 8, 15, 25, 40, 55, 70, 85, 95, 100};
  if (mv <= volts[0]) return 0;
  for (unsigned i = 1; i < sizeof(levels); ++i) {
    if (mv <= volts[i])
      return levels[i-1] + (uint32_t)(mv-volts[i-1]) * (levels[i]-levels[i-1]) / (volts[i]-volts[i-1]);
  }
  return 100;
}

void updateBattery() {
  // Seeed advises leaving VBAT_ENABLE LOW, especially while charging.
  // Divider = 1 MΩ / 510 kΩ; internal 3.0 V ADC reference at 12 bits.
  analogRead(PIN_VBAT);  // Discard first conversion.
  uint32_t sum = 0;
  for (int i = 0; i < 16; ++i) sum += analogRead(PIN_VBAT);
  float mv = (sum / 16.0f) * (3000.0f / 4096.0f) * (1510.0f / 510.0f);
  BatteryPacket p = {};
  if (mv >= 2700 && mv <= 4400) {
    p.millivolts = (uint16_t)(mv + 0.5f);
    p.percent = estimateBattery(p.millivolts);
  } else {
    p.millivolts = 0;
    p.percent = 255;
  }
  batteryData.write(&p, sizeof(p));
  if (Bluefruit.connected()) batteryData.notify(&p, sizeof(p));
  Serial.print("battery_mv="); Serial.print(p.millivolts);
  Serial.print(" battery_pct="); Serial.println(p.percent);
}

int16_t scaled(float v, float scale) {
  float x = v * scale;
  return (int16_t)constrain(x, -32768.0f, 32767.0f);
}

void setup() {
  Serial.begin(115200);
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  digitalWrite(VBAT_ENABLE, LOW);
  pinMode(VBAT_ENABLE, OUTPUT);
  analogReference(AR_INTERNAL_3_0);
  analogReadResolution(12);
  analogSampleTime(40);
  imuOK = (imu.begin() == 0);
  Bluefruit.begin();
  Bluefruit.setName("PULSE Glove");
  gloveService.begin();
  gloveData.setProperties(CHR_PROPS_READ | CHR_PROPS_NOTIFY);
  gloveData.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  gloveData.setFixedLen(sizeof(GlovePacket));
  gloveData.begin();
  batteryData.setProperties(CHR_PROPS_READ | CHR_PROPS_NOTIFY);
  batteryData.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  batteryData.setFixedLen(sizeof(BatteryPacket));
  batteryData.begin();
  delay(5);
  updateBattery();
  Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
  Bluefruit.Advertising.addService(gloveService);
  Bluefruit.ScanResponse.addName();
  Bluefruit.Advertising.restartOnDisconnect(true);
  Bluefruit.Advertising.setInterval(32, 244);
  Bluefruit.Advertising.setFastTimeout(30);
  Bluefruit.Advertising.start(0);
  Serial.println(imuOK ? "PULSE ready: IMU OK" : "PULSE error: IMU not detected");
}

void loop() {
  uint32_t now = millis();
  if (now - lastBattery >= 10000) { lastBattery = now; updateBattery(); }
  bool reading = digitalRead(BUTTON_PIN) == LOW;
  if (reading != buttonRaw) { buttonRaw = reading; buttonChangedAt = now; }
  if (now - buttonChangedAt >= 15) button = buttonRaw;
  if (now - lastSample < 20) return;
  lastSample = now;
  GlovePacket p = {};
  p.version = 1;
  p.flags = (button ? 1 : 0) | (imuOK ? 2 : 0);
  p.sequence = sequenceNumber++;
  if (imuOK) {
    float ax = imu.readFloatAccelX(), ay = imu.readFloatAccelY(), az = imu.readFloatAccelZ();
    float gx = imu.readFloatGyroX(), gy = imu.readFloatGyroY(), gz = imu.readFloatGyroZ();
    if (!filterReady) { fx = ax; fy = ay; fz = az; filterReady = true; }
    fx += 0.15f * (ax - fx); fy += 0.15f * (ay - fy); fz += 0.15f * (az - fz);
    p.roll = scaled(atan2f(fy, fz) * 180.0f / PI, 100);
    p.pitch = scaled(atan2f(-fx, sqrtf(fy * fy + fz * fz)) * 180.0f / PI, 100);
    p.ax = scaled(ax, 1000); p.ay = scaled(ay, 1000); p.az = scaled(az, 1000);
    p.gx = scaled(gx, 10); p.gy = scaled(gy, 10); p.gz = scaled(gz, 10);
  }
  gloveData.write(&p, sizeof(p));
  if (Bluefruit.connected()) gloveData.notify(&p, sizeof(p));
  if (now - lastPrint >= 250) {
    lastPrint = now;
    Serial.print("imu="); Serial.print(imuOK);
    Serial.print(" roll="); Serial.print(p.roll / 100.0f, 2);
    Serial.print(" pitch="); Serial.print(p.pitch / 100.0f, 2);
    Serial.print(" button="); Serial.print(button);
    Serial.print(" ble="); Serial.println(Bluefruit.connected());
  }
}
