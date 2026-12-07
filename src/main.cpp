#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <esp_wifi.h>

// 1. Network the ESP32 connects to (same network as your Python server)
const char* router_ssid = "Nabiee";
const char* router_pass = "andnabha";

// 2. Classroom Wi-Fi the ESP32 creates for students
const char* ap_ssid = "BIT_Attendance";
const char* ap_pass = "12345678";

// 3. Your PC's local IP running the Python Flask/FastAPI server
const char* serverUrl = "http://10.165.53.21:5000/api/esp32/macs";
// 4. URL students open on their phones (paste your VS Code HTTPS link or local IP)
//const char* studentUrl = "http://smart-attendance.local:5000";

void sendConnectedMACs() {
  wifi_sta_list_t stationList;
  esp_wifi_ap_get_sta_list(&stationList);

  if (stationList.num == 0) {
    Serial.println("No devices connected to BIT_Attendance.");
    return;
  }

  String payload = "{\"room\":\"Class_101\",\"macs\":[";
  for (int i = 0; i < stationList.num; i++) {
    wifi_sta_info_t st = stationList.sta[i];
    char macStr[18];
    sprintf(macStr, "%02X:%02X:%02X:%02X:%02X:%02X",
            st.mac[0], st.mac[1], st.mac[2], st.mac[3], st.mac[4], st.mac[5]);
    payload += "\"" + String(macStr) + "\"";
    if (i < stationList.num - 1) payload += ",";
  }
  payload += "]}";

  WiFiClientSecure client;
  client.setInsecure(); // Trust Flask's local self-signed certificate

  HTTPClient http;
  http.begin(client, serverUrl);
  http.addHeader("Content-Type", "application/json");
  int httpCode = http.POST(payload);
  Serial.printf("POST %s -> HTTP %d\n", payload.c_str(), httpCode);
  http.end();
}

void setup() {
  Serial.begin(115200);
  WiFi.mode(WIFI_AP);
  WiFi.softAP(ap_ssid, ap_pass);
  Serial.println("AP Started! Connect PC & Students to BIT_Attendance");
}

void loop() {
  sendConnectedMACs();
  delay(5000);
}