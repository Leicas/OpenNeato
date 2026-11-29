#ifndef NEATO_SERIAL_H
#define NEATO_SERIAL_H

#include <Arduino.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <functional>
#include <vector>
#include "config.h"
#include "loop_task.h"
#include "neato_commands.h"
#include "async_cache.h"

// Internal queue entry — raw callback wraps the typed one
struct CommandEntry {
    String command;
    uint8_t priority;
    std::function<void(bool, const String&)> callback;
    bool waitForResponse;
};

enum CommandPriority : uint8_t {
    PRIORITY_CRITICAL = 1,
    PRIORITY_HIGH = 2,
    PRIORITY_MEDIUM = 3,
    PRIORITY_NORMAL = 4,
};

enum QueueState {
    QUEUE_IDLE,
    QUEUE_SENDING,
    QUEUE_WAITING_RESPONSE,
    QUEUE_INTER_DELAY,
    QUEUE_UPLOAD_WAIT_REQ, // "Upload ..." sent, waiting for the robot's REQ byte
    QUEUE_UPLOAD_STREAM, // Blasting the payload
    QUEUE_UPLOAD_WAIT_ACK // Checksum sent, waiting for ACK/NAK
};

// Phases of a bulk upload, exposed for status reporting.
enum UploadPhase : uint8_t {
    UPLOAD_IDLE, // Nothing uploaded since boot
    UPLOAD_PENDING, // Queued, waits for the command queue to drain
    UPLOAD_HANDSHAKE,
    UPLOAD_SENDING,
    UPLOAD_AWAITING_ACK,
    UPLOAD_DONE,
    UPLOAD_FAILED
};

struct UploadProgress {
    UploadPhase phase = UPLOAD_IDLE;
    size_t sent = 0;
    size_t total = 0;
    String message; // Outcome text once DONE/FAILED
};

const char *uploadPhaseName(UploadPhase phase);

class NeatoSerial : public LoopTask {
public:
    NeatoSerial();
    void begin(int txPin, int rxPin);

    // Fetch GetVersion, extract serial number, and compute the SetEvent SKey.
    // Driven automatically by tick() — first attempt fires on the first loop
    // iteration, with exponential backoff retries on failure (robot may still
    // be booting). The SKey is required for all cleaning control commands.
    void initSKey();
    bool hasSKey() const { return sKey.length() > 0; }

    // Model name extracted from GetVersion at boot (e.g. "Botvac D7")
    const String& getModelName() const { return robotModelName; }

    // True while initSKey is still retrying (robot not yet identified)
    bool isIdentifying() const { return sKeyPending; }

    // -- Sensor queries (typed callbacks) ------------------------------------
    // These are transparently cached: concurrent requests are coalesced,
    // and results within the TTL window are served from cache.

    void getVersion(std::function<void(bool, const VersionData&)> callback);
    void getCharger(std::function<void(bool, const ChargerData&)> callback);
    void getBatteryAnalog(std::function<void(bool, const BatteryAnalogData&)> callback);
    void getBatteryWarranty(std::function<void(bool, const BatteryWarrantyData&)> callback);
    void getUserSettings(std::function<void(bool, const UserSettingsData&)> callback);
    void getDigitalSensors(std::function<void(bool, const DigitalSensorData&)> callback);
    void getDigitalSensors(std::function<void(bool, const DigitalSensorData&)> callback, CommandPriority priority);
    void getMotors(std::function<void(bool, const MotorData&)> callback);
    void getMotors(std::function<void(bool, const MotorData&)> callback, CommandPriority priority);
    void getState(std::function<void(bool, const RobotState&)> callback);
    void getErr(std::function<void(bool, const ErrorData&)> callback);
    void getErrClear(std::function<void(bool, const ErrorData&)> callback);
    void getLdsScan(std::function<void(bool, const LdsScanData&)> callback);
    void getRobotPos(bool smooth, std::function<void(bool, const RobotPosData&)> callback);
    // -- Action commands (fire-and-forget by default) ------------------------

    bool clean(const String& action, std::function<void(bool)> callback = nullptr);
    bool testMode(bool enable, std::function<void(bool)> callback = nullptr);
    bool playSound(SoundId soundId, std::function<void(bool)> callback = nullptr);
    bool setLdsRotation(bool on, std::function<void(bool)> callback = nullptr);
    bool setMotorWheels(int leftMM, int rightMM, int speedMMs, std::function<void(bool)> callback = nullptr);
    bool setMotorBrush(int rpm, std::function<void(bool)> callback = nullptr);
    bool setMotorVacuum(bool on, int speedPercent = 80, std::function<void(bool)> callback = nullptr);
    bool setMotorSideBrush(bool on, int powerMw = 5000, std::function<void(bool)> callback = nullptr);


    // Set a single robot user setting via "SetUserSettings <key> <value>".
    // Invalidates the user settings cache.
    bool setUserSetting(const String& key, const String& value, std::function<void(bool)> callback = nullptr);

    // Set robot navigation mode via "SetNavigationMode <mode>".
    // Valid modes: "Normal", "Gentle", "Deep", "Quick".
    bool setNavigationMode(const String& mode, std::function<void(bool)> callback = nullptr);

    // Power control: sends TestMode On, then SetSystemMode after inter-command delay.
    // SetSystemMode is fire-and-forget because restart/shutdown can drop serial or ESP power.
    // action = "restart" (PowerCycle) or "shutdown" (Shutdown).
    bool powerControl(const String& action, std::function<void(bool)> callback = nullptr);

    // Clear all UI errors/warnings via "SetUIError clearall".
    bool clearErrors(std::function<void(bool)> callback = nullptr);
    bool newBattery(std::function<void(bool)> callback = nullptr);

    // -- Raw command (temporary debug endpoint) --------------------------------
    bool sendRaw(const String& cmd, std::function<void(bool, const String&)> callback);

    // -- Bulk file upload ------------------------------------------------------
    // Hands a file to the robot with "Upload <kind> size N" followed by a raw
    // byte blast and a 32-bit byte-sum checksum (the robot's own upload
    // protocol). The transfer takes over the UART once the queue is idle;
    // queued commands resume afterwards. `data` is moved in and released when
    // the transfer ends. Returns false if a transfer is already in flight.
    bool uploadFile(const String& kind, std::vector<uint8_t>&& data,
                    std::function<void(bool, const String&)> callback = nullptr);
    bool isUploading() const { return upload.phase >= UPLOAD_PENDING && upload.phase <= UPLOAD_AWAITING_ACK; }
    const UploadProgress& getUploadProgress() const { return upload; }

    // Ask the robot to forget its WiFi network and bring up its setup access
    // point ("SetWifi reset_network", needs the SKey). Fire-and-forget: the
    // robot drops the console reply while it reconfigures the radio.
    bool resetNetwork(std::function<void(bool)> callback = nullptr);

    // -- Quiet window ----------------------------------------------------------
    // Hold the command queue for `ms` milliseconds: queued commands are failed
    // at once (so nothing stale fires when the window ends), new ones are
    // rejected immediately, and unsolicited UART output (robot console/log
    // lines) is handed to the idle line callback instead of being flushed.
    // Used while the robot provisions itself after a network reset so our
    // polling does not interfere. Calling pauseQueue again restarts the window.
    void pauseQueue(unsigned long ms);
    void resumeQueue();
    bool isQueuePaused() const { return queuePauseMs != 0; }
    unsigned long queuePausedRemainingMs() const;
    void setIdleLineCallback(std::function<void(const String&)> cb) { idleLineCallback = cb; }

    // True while ManualCleanManager drives the wheels (see setManualCleanActive).
    bool isManualCleanActive() const { return manualCleanActive; }

    // -- Cache invalidation --------------------------------------------------
    // Call after actions that change robot state (cleaning, test mode, etc.)
    // so the next poll fetches fresh data instead of returning stale cache.

    void invalidateState();
    void invalidateAll();

    // -- Manual clean state override -----------------------------------------
    // When set, getState() patches uiState to "UIMGR_STATE_MANUALCLEANING"
    // since the robot reports TESTMODE during manual clean.
    void setManualCleanActive(bool active) { manualCleanActive = active; }

    // -- Logger hook ---------------------------------------------------------

    // Callback: (command, status, elapsed_ms, raw_response, queue_depth_before, response_bytes, cache_age_ms)
    // cache_age_ms: 0 = fresh serial fetch, >0 = served from cache (age in ms)
    using LoggerCallback =
            std::function<void(const String&, CommandStatus, unsigned long, const String&, int, size_t, unsigned long)>;
    void setLogger(LoggerCallback logger) { loggerCallback = logger; }

    // -- Clean start hook ----------------------------------------------------
    // Called from clean() when a new cleaning session starts (house/spot).
    // Used by CleaningHistory to switch to active polling immediately.
    void onCleanStart(std::function<void()> cb) { cleanStartCallback = cb; }

    // -- Navigation mode getter ----------------------------------------------
    // Called from clean() before house clean to send SetNavigationMode.
    // Returns the stored nav mode string (e.g. "Normal", "Gentle").
    void setNavModeGetter(std::function<String()> getter) { navModeGetter = getter; }

    // -- Status --------------------------------------------------------------

    // Both read `queue`, which the AsyncTCP task writes -- see queueMutex below.
    bool isBusy() const;
    int queueDepth() const;

private:
    void tick() override; // Called every loop() iteration (intervalMs = 0 — UART state machine)

    HardwareSerial& uart = Serial1;
    std::vector<CommandEntry> queue;

    // -- Two tasks, one queue ------------------------------------------------
    //
    // enqueue() runs on the **AsyncTCP** task: the HTTP handlers reach it in a
    // straight line -- GET /api/sensors -> getDigitalSensors() ->
    // digitalCache.get() -> the fetcher -> enqueue() -> queue.insert(). tick(),
    // dequeueNext() and queue.erase() run on the **Arduino loop** task. None of
    // it was synchronised: a std::vector mutated from both sides.
    //
    // An insert landing inside an erase loses or mangles an entry. A lost entry
    // is a callback that never fires, which is what left one endpoint
    // unanswered for hours at a time on this bridge (every request to it timing
    // out while the others answered) until the heap ran out and it rebooted; a
    // mangled one is a panic, or a command that goes out empty.
    //
    // The queue is only ever touched under this mutex, and **no callback is
    // invoked while holding it** -- a rejected caller's callback is free to
    // enqueue again.
    mutable SemaphoreHandle_t queueMutex = xSemaphoreCreateMutex();
    void takeQueue() const { xSemaphoreTake(queueMutex, portMAX_DELAY); }
    void giveQueue() const { xSemaphoreGive(queueMutex); }
    QueueState state = QUEUE_IDLE;
    bool manualCleanActive = false;

    // SetEvent security key (computed from robot serial number at boot)
    String sKey;

    // Robot model name extracted from GetVersion at boot
    String robotModelName;

    // initSKey retry state — retries with exponential backoff if GetVersion
    // fails at boot (e.g. robot still booting, UART not ready yet).
    bool sKeyPending = true;
    unsigned long sKeyRetryAt = 0;
    unsigned long sKeyRetryDelay = SKEY_RETRY_INITIAL_MS;

    // Build a SetEvent command string: "SetEvent event <evt> SKey <sKey>"
    String buildSetEvent(const char *event) const;

    // Logger hook
    LoggerCallback loggerCallback;

    // Clean start hook
    std::function<void()> cleanStartCallback;

    // Navigation mode getter (reads from SettingsManager)
    std::function<String()> navModeGetter;

    // Current command in flight
    String currentCommand;
    String responseBuffer;
    std::function<void(bool, const String&)> currentCallback;
    bool currentWaitForResponse = true;
    unsigned long commandSentAt = 0;
    unsigned long delayStartedAt = 0;
    int queueDepthAtStart = 0; // Queue depth when current command started

    // Enqueue a raw command with callback and priority.
    // Lower number = higher priority (1 highest).
    bool enqueue(const String& command, std::function<void(bool, const String&)> callback,
                 CommandPriority priority = PRIORITY_NORMAL, bool waitForResponse = true);

    // Wrap action command callback (just success/fail, no response body)
    static std::function<void(bool, const String&)> wrapAction(std::function<void(bool)> callback);

    void dequeueNext();
    void sendCurrentCommand();
    void completeCommand(CommandStatus status, const String& response);

    // Validate that the response starts with the expected command echo.
    // Returns true if the echo matches (or cannot be checked), false if desynced.
    bool validateResponseEcho(const String& response) const;

    // Drain all pending bytes from the UART receive buffer.
    void flushUartRx();

    // -- Bulk upload state -----------------------------------------------------
    UploadProgress upload;
    std::vector<uint8_t> uploadData;
    String uploadCommand;
    std::function<void(bool, const String&)> uploadCallback;
    unsigned long uploadStartedAt = 0;
    unsigned long uploadPhaseStartedAt = 0;
    unsigned long uploadLastWriteAt = 0;
    size_t uploadBytesSinceGap = 0;
    bool uploadNakSeen = false; // NAK byte arrived mid-stream; judged once the blast is complete
    String uploadRxText; // Printable robot output captured during handshake/ack

    void startUpload();
    void tickUploadHandshake();
    void tickUploadStream();
    void tickUploadAck();
    void finishUpload(bool ok, const String& message);
    void collectUploadByte(char c);

    // -- Quiet window state ----------------------------------------------------
    unsigned long queuePausedAt = 0; // millis() when the window started
    unsigned long queuePauseMs = 0; // Window length; 0 = not paused (wrap-safe elapsed check)
    std::function<void(const String&)> idleLineCallback;
    String idleLineBuffer;
    void readIdleLines();

    // Fail every queued command (callback false) and empty the queue.
    void dropQueued(const char *why);

    // -- Async caches (one per sensor type) ----------------------------------
    // Each cache owns a fetch function that enqueues the serial command.

    AsyncCache<VersionData> versionCache;
    AsyncCache<ChargerData> chargerCache;
    AsyncCache<BatteryAnalogData> analogCache;
    AsyncCache<BatteryWarrantyData> warrantyCache;
    AsyncCache<DigitalSensorData> digitalCache;
    AsyncCache<MotorData> motorCache;
    AsyncCache<RobotState> stateCache;
    AsyncCache<ErrorData> errCache;
    AsyncCache<LdsScanData> ldsCache;
    AsyncCache<RobotPosData> robotPosRawCache;
    AsyncCache<RobotPosData> robotPosSmoothCache;
    AsyncCache<UserSettingsData> userSettingsCache;

    // Raw (uncached) fetch methods — enqueue the command and parse response
    void fetchVersion(std::function<void(bool, const VersionData&)> callback);
    void fetchCharger(std::function<void(bool, const ChargerData&)> callback);
    void fetchBatteryAnalog(std::function<void(bool, const BatteryAnalogData&)> callback);
    void fetchBatteryWarranty(std::function<void(bool, const BatteryWarrantyData&)> callback);
    void fetchDigitalSensors(std::function<void(bool, const DigitalSensorData&)> callback,
                             CommandPriority priority = PRIORITY_NORMAL);
    void fetchMotors(std::function<void(bool, const MotorData&)> callback, CommandPriority priority = PRIORITY_NORMAL);
    void fetchState(std::function<void(bool, const RobotState&)> callback);
    void fetchErr(std::function<void(bool, const ErrorData&)> callback);
    void fetchErrClear(std::function<void(bool, const ErrorData&)> callback);
    void fetchLdsScan(std::function<void(bool, const LdsScanData&)> callback);
    void fetchRobotPos(const char *cmd, std::function<void(bool, const RobotPosData&)> callback);
    void fetchUserSettings(std::function<void(bool, const UserSettingsData&)> callback);
};

#endif // NEATO_SERIAL_H
