// Shared Wi-Fi + MQTT connection for both desk ESP32-S3 boards.
//
// AI-assisted: initial version generated with Claude (Anthropic), then
// reviewed and tested by the team.

#include "desk_net.h"

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>

#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "mqtt_client.h"
#include "nvs_flash.h"

static const char *TAG = "desk_net";

#define RECONNECT_MIN_MS  500
#define RECONNECT_MAX_MS  10000
#define MQTT_KEEPALIVE_S  15
#define RX_BUF_SIZE       512

static esp_mqtt_client_handle_t s_mqtt;
static atomic_bool s_connected = false;  // MQTT session up (set by MQTT events only)
static atomic_bool s_have_ip = false;    // Wi-Fi up with an IP
static const char *const *s_topics;
static int s_n_topics;
static desk_msg_cb s_on_message;

static esp_timer_handle_t s_wifi_retry_timer;
static int s_retry_ms = RECONNECT_MIN_MS;
static char s_status_topic[64];

// Buffer for reassembling chunked MQTT messages if data arrives across events
static char s_rx_topic[96];
static int s_rx_topic_len;
static char s_rx_buf[RX_BUF_SIZE];
static int s_rx_total_len;

static void wifi_retry_cb(void *arg)
{
    esp_wifi_connect();
}

static void schedule_wifi_retry(void)
{
    if (!s_wifi_retry_timer) {
        return;
    }
    esp_timer_stop(s_wifi_retry_timer);
    esp_timer_start_once(s_wifi_retry_timer, (uint64_t)s_retry_ms * 1000ULL);
    s_retry_ms = (s_retry_ms < RECONNECT_MAX_MS / 2) ? s_retry_ms * 2 : RECONNECT_MAX_MS;
}

static void wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        // Only s_have_ip changes here. s_connected is left to the MQTT events:
        // after a quick Wi-Fi blip the TCP session can survive, and then
        // MQTT_EVENT_CONNECTED never fires again to set it back to true.
        atomic_store(&s_have_ip, false);
        ESP_LOGW(TAG, "Wi-Fi disconnected, retrying in %d ms", s_retry_ms);
        schedule_wifi_retry();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        s_retry_ms = RECONNECT_MIN_MS;
        atomic_store(&s_have_ip, true);
        if (s_wifi_retry_timer) {
            esp_timer_stop(s_wifi_retry_timer);
        }
        ESP_LOGI(TAG, "Wi-Fi connected, IP " IPSTR, IP2STR(&e->ip_info.ip));
        if (s_mqtt && !atomic_load(&s_connected)) {
            // Connect now instead of waiting out esp-mqtt's 10 s retry timer
            // (harmless ESP_FAIL if the client isn't waiting to reconnect)
            esp_mqtt_client_reconnect(s_mqtt);
        }
    }
}

static void mqtt_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    esp_mqtt_event_handle_t e = (esp_mqtt_event_handle_t)data;
    switch ((esp_mqtt_event_id_t)id) {
    case MQTT_EVENT_CONNECTED:
        atomic_store(&s_connected, true);
        ESP_LOGI(TAG, "MQTT connected");
        if (s_status_topic[0]) {
            esp_mqtt_client_publish(s_mqtt, s_status_topic, "{\"online\":true}", 0, 1, 1);
        }
        for (int i = 0; i < s_n_topics; i++) {
            esp_mqtt_client_subscribe(s_mqtt, s_topics[i], 1);
        }
        break;
    case MQTT_EVENT_DISCONNECTED:
        atomic_store(&s_connected, false);
        ESP_LOGW(TAG, "MQTT disconnected (the client reconnects automatically)");
        break;
    case MQTT_EVENT_DATA:
        if (!s_on_message) {
            break;
        }
        // Fast path: message arrived in a single chunk
        if (e->current_data_offset == 0 && e->data_len == e->total_data_len) {
            if (e->topic_len > 0) {
                s_on_message(e->topic, e->topic_len, e->data, e->data_len);
            }
            break;
        }
        // Reassemble multi-chunk messages if they fit in RX_BUF_SIZE
        if (e->total_data_len <= 0 || e->total_data_len > RX_BUF_SIZE) {
            ESP_LOGW(TAG, "dropping oversized MQTT message (%d bytes)", e->total_data_len);
            s_rx_total_len = 0;
            break;
        }
        if (e->current_data_offset == 0) {
            int tlen = e->topic_len < (int)sizeof(s_rx_topic) ? e->topic_len : (int)sizeof(s_rx_topic);
            memcpy(s_rx_topic, e->topic, tlen);
            s_rx_topic_len = tlen;
            s_rx_total_len = e->total_data_len;
        }
        if (s_rx_total_len == e->total_data_len &&
            e->current_data_offset >= 0 &&
            e->current_data_offset + e->data_len <= s_rx_total_len) {
            memcpy(s_rx_buf + e->current_data_offset, e->data, e->data_len);
            if (e->current_data_offset + e->data_len == s_rx_total_len && s_rx_topic_len > 0) {
                s_on_message(s_rx_topic, s_rx_topic_len, s_rx_buf, s_rx_total_len);
                s_rx_total_len = 0;
            }
        }
        break;
    default:
        break;
    }
}

void desk_net_start(const char *ssid, const char *pass, const char *host, int port,
                    const char *client_id, const char *const *topics, int n_topics,
                    desk_msg_cb on_message)
{
    s_topics = topics;
    s_n_topics = n_topics;
    s_on_message = on_message;

    // NVS is required by the Wi-Fi driver
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);

    esp_timer_create_args_t timer_args = {
        .callback = wifi_retry_cb,
        .name = "wifi_retry",
    };
    ESP_ERROR_CHECK(esp_timer_create(&timer_args, &s_wifi_retry_timer));

    // Wi-Fi station
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t init_cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init_cfg));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event, NULL));

    wifi_config_t wifi_cfg = {0};
    strlcpy((char *)wifi_cfg.sta.ssid, ssid, sizeof(wifi_cfg.sta.ssid));
    strlcpy((char *)wifi_cfg.sta.password, pass, sizeof(wifi_cfg.sta.password));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_cfg));
    ESP_ERROR_CHECK(esp_wifi_start());

    // MQTT client: keeps retrying until Wi-Fi and the broker are reachable
    static char uri[96];
    static const char lwt_msg[] = "{\"online\":false}";
    snprintf(uri, sizeof(uri), "mqtt://%s:%d", host, port);
    snprintf(s_status_topic, sizeof(s_status_topic), "desk/status/%s",
             (client_id && client_id[0]) ? client_id : "esp32");
    esp_mqtt_client_config_t mqtt_cfg = {
        .broker.address.uri = uri,
        .credentials.client_id = client_id,
        .session.keepalive = MQTT_KEEPALIVE_S,
        .session.last_will = {
            .topic = s_status_topic,
            .msg = lwt_msg,
            .msg_len = (int)sizeof(lwt_msg) - 1,
            .qos = 1,
            .retain = 1,
        },
    };
    s_mqtt = esp_mqtt_client_init(&mqtt_cfg);
    if (!s_mqtt) {
        ESP_LOGE(TAG, "esp_mqtt_client_init failed");
        return;
    }
    ESP_ERROR_CHECK(esp_mqtt_client_register_event(s_mqtt, ESP_EVENT_ANY_ID, mqtt_event, NULL));
    ESP_ERROR_CHECK(esp_mqtt_client_start(s_mqtt));
    ESP_LOGI(TAG, "connecting to Wi-Fi \"%s\" and broker %s", ssid, uri);
}

bool desk_net_connected(void)
{
    return atomic_load(&s_have_ip) && atomic_load(&s_connected);
}

bool desk_net_publish_ex(const char *topic, const char *payload, int qos, bool retain)
{
    if (!desk_net_connected() || !s_mqtt) {
        return false;
    }
    return esp_mqtt_client_publish(s_mqtt, topic, payload, 0, qos, retain ? 1 : 0) >= 0;
}

bool desk_net_publish(const char *topic, const char *payload)
{
    return desk_net_publish_ex(topic, payload, 0, false);
}

bool desk_net_topic_is(const char *topic, int topic_len, const char *expected)
{
    return (int)strlen(expected) == topic_len && strncmp(topic, expected, topic_len) == 0;
}
