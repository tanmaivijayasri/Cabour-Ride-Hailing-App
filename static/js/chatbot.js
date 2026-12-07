document.addEventListener("DOMContentLoaded", () => {
  const toggle = document.getElementById("chat-toggle");
  const panel = document.getElementById("chat-panel");
  const closeBtn = document.getElementById("chat-close");
  const form = document.getElementById("chat-form");
  const input = document.getElementById("chat-input");
  const messages = document.getElementById("chat-messages");

  const langSelect = document.getElementById("vc-lang-select");
  const fabMicBtn = document.getElementById("vc-fab-mic");
  const voiceBtn = document.getElementById("vc-voice-btn");
  const modeBadge = document.getElementById("vc-mode-badge");
  const voiceBar = document.getElementById("vc-voice-bar");
  const voiceDot = document.getElementById("vc-voice-dot");
  const voiceStatus = document.getElementById("vc-voice-status");
  const draftToggle = document.getElementById("vc-draft-toggle");

  const draftCard = document.getElementById("vc-ride-draft");
  const draftPickup = document.getElementById("vc-draft-pickup");
  const draftDrop = document.getElementById("vc-draft-drop");
  const draftVehicle = document.getElementById("vc-draft-vehicle");
  const draftFare = document.getElementById("vc-draft-fare");
  const draftSendOtpBtn = document.getElementById("vc-draft-send-otp");
  const draftOtpInput = document.getElementById("vc-draft-otp");
  const draftOtpHint = document.getElementById("vc-draft-otp-hint");
  const draftCam = document.getElementById("vc-draft-cam");
  const draftRecStart = document.getElementById("vc-draft-rec-start");
  const draftRecStop = document.getElementById("vc-draft-rec-stop");
  const draftVideoFile = document.getElementById("vc-draft-video-file");
  const draftVideoStatus = document.getElementById("vc-draft-video-status");
  const draftConfirmBtn = document.getElementById("vc-draft-confirm");
  const draftMsg = document.getElementById("vc-draft-msg");

  if (!toggle || !panel) return;

  // Restore saved language preference
  const savedLang = localStorage.getItem("vc_assistant_lang");
  if (savedLang && ["auto", "en", "te"].includes(savedLang) && langSelect) {
    langSelect.value = savedLang;
  }
  if (langSelect) {
    langSelect.addEventListener("change", () => {
      localStorage.setItem("vc_assistant_lang", langSelect.value);
      if (voiceActive && activeMode === "live" && liveWs && liveWs.readyState === WebSocket.OPEN) {
        const langNote = langSelect.value === "te"
          ? "Please reply ONLY in Telugu (తెలుగు) from now on, while passing exact English location names to tools."
          : langSelect.value === "en"
            ? "Please reply ONLY in English from now on."
            : "Auto-detect language: reply in English for English speech and Telugu (తెలుగు) for Telugu speech.";
        liveWs.send(JSON.stringify({
          clientContent: {
            turns: [{ role: "user", parts: [{ text: langNote }] }],
            turnComplete: true,
          },
        }));
      } else if (voiceActive && activeMode === "fallback") {
        stopFallbackSpeech();
        listenFallbackTurn();
      }
    });
  }

  function getLang() {
    return langSelect ? langSelect.value : "auto";
  }

  // Assistant state
  let voiceConfig = null;
  let voiceActive = false;
  let activeMode = "text"; // "text" | "live" | "fallback"
  let liveWs = null;
  let liveSetupDone = false;
  let liveConnectedOnce = false;

  // Audio capture / playback state (Web Audio + Native Android bridge)
  let micStream = null;
  let micCtx = null;
  let micProc = null;
  let playCtx = null;
  let nextPlayTime = 0;
  let activeSources = [];

  // Fallback STT / TTS state
  let webRecognition = null;
  let fallbackBusy = false;
  let lastResolvedLang = "en";

  // Live transcription bubble references
  let liveUserBubble = null;
  let liveBotBubble = null;
  let sawOutputTranscriptionThisTurn = false;

  // Ride Draft state
  const draftState = {
    pickup: "",
    drop: "",
    vehicle_type: "",
    fare: null,
    all_fares: null,
    distance_km: null,
    duration_min: null,
    otp: "",
    video_path: "",
  };

  // Inline video capture state
  let camStream = null;
  let camRecorder = null;
  let camChunks = [];

  function hasNativeVoiceBridge() {
    return typeof window.AndroidVoice !== "undefined" && window.AndroidVoice !== null;
  }

  function addMessage(text, who, isInterim = false) {
    const div = document.createElement("div");
    div.className = `chat-msg ${who}${isInterim ? " interim" : ""}`;
    div.textContent = text;
    messages.appendChild(div);
    messages.scrollTop = messages.scrollHeight;
    return div;
  }

  function appendTranscript(who, delta) {
    if (!delta) return;
    if (who === "user") {
      if (!liveUserBubble) {
        liveUserBubble = addMessage(delta, "user", true);
      } else {
        liveUserBubble.textContent += delta;
      }
    } else {
      if (!liveBotBubble) {
        liveBotBubble = addMessage(delta, "bot", true);
      } else {
        liveBotBubble.textContent += delta;
      }
    }
    messages.scrollTop = messages.scrollHeight;
  }

  function finalizeTurnBubbles() {
    if (liveUserBubble) {
      liveUserBubble.classList.remove("interim");
      liveUserBubble = null;
    }
    if (liveBotBubble) {
      liveBotBubble.classList.remove("interim");
      liveBotBubble = null;
    }
    sawOutputTranscriptionThisTurn = false;
  }

  function setStatus(mode, text, dotState = "") {
    activeMode = mode;
    if (modeBadge) {
      modeBadge.className = "vc-badge" + (mode === "live" ? " live" : mode === "fallback" ? " fallback" : "");
      modeBadge.textContent = mode === "live" ? "Live" : mode === "fallback" ? "Fallback" : "Text";
    }
    if (voiceBar) voiceBar.hidden = false;
    if (voiceStatus && text) voiceStatus.textContent = text;
    if (voiceDot) {
      voiceDot.className = "vc-dot" + (dotState ? ` ${dotState}` : "");
    }
  }

  function showDraftCard(show = true) {
    if (draftCard) draftCard.hidden = !show;
  }

  function showDraftMessage(text, ok) {
    if (!draftMsg) return;
    if (!text) {
      draftMsg.hidden = true;
      draftMsg.textContent = "";
      return;
    }
    draftMsg.hidden = false;
    draftMsg.className = `vc-draft-msg ${ok ? "ok" : "err"}`;
    draftMsg.textContent = text;
  }

  function syncDraftUi() {
    if (draftPickup && draftState.pickup) draftPickup.value = draftState.pickup;
    if (draftDrop && draftState.drop) draftDrop.value = draftState.drop;
    if (draftVehicle) draftVehicle.value = draftState.vehicle_type || "";
    if (draftOtpInput && draftState.otp && !draftOtpInput.value) {
      draftOtpInput.value = draftState.otp;
    }
    if (draftFare) {
      if (draftState.vehicle_type && draftState.fare != null && draftState.distance_km != null) {
        draftFare.textContent = `₹${draftState.fare} · ${draftState.distance_km} km (${draftState.duration_min || "?"} min)`;
      } else if (draftState.all_fares && draftState.distance_km != null) {
        draftFare.textContent = `Choose vehicle · ${draftState.distance_km} km`;
      } else {
        draftFare.textContent = "Select route";
      }
    }
  }

  async function loadVoiceConfig(force = false) {
    if (voiceConfig && !force) return voiceConfig;
    try {
      const res = await fetch("/api/voice/config");
      const data = await res.json();
      if (data.ok) {
        voiceConfig = data;
        populateLocationSelects(data.locations || []);
        if (data.booking_screen_otp && draftOtpHint) {
          draftOtpHint.hidden = false;
          draftOtpHint.textContent = `Screen OTP: ${data.booking_screen_otp}`;
        }
      }
      return data;
    } catch (err) {
      return null;
    }
  }

  function populateLocationSelects(locations) {
    if (!draftPickup || !draftDrop) return;
    const prevP = draftPickup.value || draftState.pickup;
    const prevD = draftDrop.value || draftState.drop;
    const optsHtml = locations
      .map((l) => `<option value="${escapeHtml(l.name)}">${escapeHtml(l.name)}</option>`)
      .join("");
    draftPickup.innerHTML = `<option value="">Pickup location...</option>${optsHtml}`;
    draftDrop.innerHTML = `<option value="">Drop location...</option>${optsHtml}`;
    if (prevP) draftPickup.value = prevP;
    if (prevD) draftDrop.value = prevD;
  }

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function requestQuote(pickup, drop, vehicleType) {
    if (!pickup || !drop || pickup === drop) {
      draftState.fare = null;
      draftState.distance_km = null;
      syncDraftUi();
      return { ok: false, error: "Choose two different approved locations." };
    }
    try {
      const res = await fetch("/api/voice/quote", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          pickup,
          drop,
          vehicle_type: vehicleType || draftState.vehicle_type || "car",
          language: getLang(),
        }),
      });
      const data = await res.json();
      if (data.ok) {
        draftState.pickup = data.pickup;
        draftState.drop = data.drop;
        draftState.vehicle_type = vehicleType ? data.vehicle_type : "";
        draftState.fare = vehicleType ? data.fare : null;
        draftState.all_fares = data.all_fares || null;
        draftState.distance_km = data.distance_km;
        draftState.duration_min = data.duration_min;
        showDraftCard(true);
        syncDraftUi();
        showDraftMessage("", true);
      } else {
        showDraftMessage(data.error || "Could not quote route.", false);
      }
      return data;
    } catch (err) {
      return { ok: false, error: err.message };
    }
  }

  async function sendBookingOtp() {
    showDraftCard(true);
    draftSendOtpBtn.disabled = true;
    try {
      const res = await fetch("/api/voice/send-otp", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const data = await res.json();
      if (data.ok) {
        showDraftMessage(data.message || "Booking OTP sent.", true);
        if (data.screen_otp && draftOtpHint) {
          draftOtpHint.hidden = false;
          draftOtpHint.textContent = `Screen OTP: ${data.screen_otp}`;
        }
      } else {
        showDraftMessage(data.error || "Failed to send OTP.", false);
      }
      return data;
    } catch (err) {
      showDraftMessage("Network error sending OTP.", false);
      return { ok: false, error: err.message };
    } finally {
      draftSendOtpBtn.disabled = false;
    }
  }

  async function uploadPreRideVideoBlob(blob, filename) {
    const formData = new FormData();
    formData.append("video", blob, filename || "clip.webm");
    draftVideoStatus.textContent = "Uploading verification video...";
    try {
      const res = await fetch("/upload-video/ride_pre", {
        method: "POST",
        body: formData,
      });
      const data = await res.json();
      if (data.ok) {
        draftState.video_path = data.path;
        draftVideoStatus.textContent = "Video attached ✓";
        showDraftMessage("", true);
        return data;
      }
      draftVideoStatus.textContent = "Upload failed: " + (data.error || "error");
      return data;
    } catch (err) {
      draftVideoStatus.textContent = "Upload failed: " + err.message;
      return { ok: false, error: err.message };
    }
  }

  function stopInlineCameraTracks() {
    if (camStream) {
      camStream.getTracks().forEach((t) => t.stop());
      camStream = null;
    }
    if (draftCam) {
      draftCam.srcObject = null;
      draftCam.hidden = true;
    }
  }

  async function startInlineVideoCapture() {
    showDraftCard(true);
    if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia && typeof MediaRecorder !== "undefined") {
      try {
        camStream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: "user" },
          audio: true,
        });
        draftCam.srcObject = camStream;
        draftCam.hidden = false;
        await draftCam.play();

        camChunks = [];
        const mimeType = MediaRecorder.isTypeSupported("video/webm") ? "video/webm" : "";
        camRecorder = mimeType ? new MediaRecorder(camStream, { mimeType }) : new MediaRecorder(camStream);
        camRecorder.ondataavailable = (e) => {
          if (e.data && e.data.size > 0) camChunks.push(e.data);
        };
        camRecorder.onstop = async () => {
          const blob = new Blob(camChunks, { type: "video/webm" });
          stopInlineCameraTracks();
          draftRecStart.hidden = false;
          draftRecStop.hidden = true;
          await uploadPreRideVideoBlob(blob, "ride_pre.webm");
        };
        camRecorder.start();
        draftRecStart.hidden = true;
        draftRecStop.hidden = false;
        draftVideoStatus.textContent = "Recording (up to 6s)... tap Stop & Attach.";
        setTimeout(() => {
          if (camRecorder && camRecorder.state === "recording") {
            camRecorder.stop();
          }
        }, 6500);
        return { ok: true, method: "webrtc" };
      } catch (err) {
        stopInlineCameraTracks();
      }
    }

    // Fallback for Android WebView over HTTP (non-secure origin) or browsers without MediaRecorder
    if (draftVideoFile) {
      draftVideoStatus.textContent = "Opening device camera for short video...";
      draftVideoFile.value = "";
      draftVideoFile.click();
      return { ok: true, method: "file_capture" };
    }
    draftVideoStatus.textContent = "Camera unavailable.";
    return { ok: false, error: "Camera unavailable." };
  }

  if (draftVideoFile) {
    draftVideoFile.addEventListener("change", async () => {
      const file = draftVideoFile.files && draftVideoFile.files[0];
      if (!file) return;
      await uploadPreRideVideoBlob(file, file.name || "ride_pre.mp4");
    });
  }
  if (draftRecStart) {
    draftRecStart.addEventListener("click", () => startInlineVideoCapture());
  }
  if (draftRecStop) {
    draftRecStop.addEventListener("click", () => {
      if (camRecorder && camRecorder.state !== "inactive") {
        camRecorder.stop();
      }
    });
  }

  async function confirmRideBooking(overrides = {}) {
    showDraftCard(true);
    const pickup = overrides.pickup || (draftPickup ? draftPickup.value : "") || draftState.pickup;
    const drop = overrides.drop || (draftDrop ? draftDrop.value : "") || draftState.drop;
    const vehicleType = overrides.vehicle_type || (draftVehicle ? draftVehicle.value : "") || draftState.vehicle_type || "";
    const rawOtp = overrides.otp || (draftOtpInput ? draftOtpInput.value : "") || draftState.otp || "";
    const otp = String(rawOtp).replace(/\D/g, "");
    const videoPath = overrides.video_path || draftState.video_path;

    if (!pickup || !drop) {
      const msg = "Please select pickup and drop locations first.";
      showDraftMessage(msg, false);
      return { ok: false, error: msg };
    }
    if (!vehicleType) {
      const msg = "Please choose a vehicle type (Bike, Auto, or Car).";
      showDraftMessage(msg, false);
      return { ok: false, error: msg };
    }
    if (!otp || otp.length !== 6) {
      const msg = "Please enter the 6-digit booking OTP.";
      showDraftMessage(msg, false);
      return { ok: false, error: msg };
    }
    if (!videoPath) {
      const msg = "Please record and attach your short pre-ride verification video.";
      showDraftMessage(msg, false);
      return { ok: false, error: msg, needs_video: true };
    }

    draftConfirmBtn.disabled = true;
    try {
      const res = await fetch("/api/voice/book", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          pickup,
          drop,
          vehicle_type: vehicleType,
          otp,
          video_path: videoPath,
        }),
      });
      const data = await res.json();
      if (data.ok) {
        draftState.otp = "";
        draftState.video_path = "";
        if (draftOtpInput) draftOtpInput.value = "";
        draftVideoStatus.textContent = "Ride confirmed!";
        showDraftMessage(`Booked ${data.ride_code} (₹${data.fare})!`, true);
        addMessage(
          `✅ Ride confirmed! ID: ${data.ride_code} (${data.pickup} → ${data.drop}, ${data.vehicle_type}, ₹${data.fare}).`,
          "bot"
        );
      } else {
        showDraftMessage(data.error || "Could not confirm booking.", false);
      }
      return data;
    } catch (err) {
      showDraftMessage("Network error confirming booking.", false);
      return { ok: false, error: err.message };
    } finally {
      draftConfirmBtn.disabled = false;
    }
  }

  // Wire Ride Draft UI events
  if (draftToggle) {
    draftToggle.addEventListener("click", async () => {
      await loadVoiceConfig();
      showDraftCard(draftCard.hidden);
    });
  }
  if (draftPickup) {
    draftPickup.addEventListener("change", () => {
      draftState.pickup = draftPickup.value;
      requestQuote(draftState.pickup, draftDrop.value, draftVehicle.value);
    });
  }
  if (draftDrop) {
    draftDrop.addEventListener("change", () => {
      draftState.drop = draftDrop.value;
      requestQuote(draftPickup.value, draftState.drop, draftVehicle.value);
    });
  }
  if (draftVehicle) {
    draftVehicle.addEventListener("change", () => {
      draftState.vehicle_type = draftVehicle.value;
      if (draftPickup.value && draftDrop.value) {
        requestQuote(draftPickup.value, draftDrop.value, draftState.vehicle_type);
      }
    });
  }
  if (draftOtpInput) {
    draftOtpInput.addEventListener("input", () => {
      draftState.otp = draftOtpInput.value.trim();
    });
  }
  if (draftSendOtpBtn) draftSendOtpBtn.addEventListener("click", sendBookingOtp);
  if (draftConfirmBtn) draftConfirmBtn.addEventListener("click", () => confirmRideBooking());

  // --- Base64 <-> Int16 PCM helpers ---
  function int16ToBase64(int16Arr) {
    const bytes = new Uint8Array(int16Arr.buffer, int16Arr.byteOffset, int16Arr.byteLength);
    let binary = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return btoa(binary);
  }

  function base64ToInt16(b64) {
    const binary = atob(b64);
    const len = binary.length;
    const bytes = new Uint8Array(len);
    for (let i = 0; i < len; i++) {
      bytes[i] = binary.charCodeAt(i);
    }
    return new Int16Array(bytes.buffer);
  }

  function downsampleTo16kInt16(float32Arr, inputRate) {
    if (inputRate === 16000) {
      const out = new Int16Array(float32Arr.length);
      for (let i = 0; i < float32Arr.length; i++) {
        const s = Math.max(-1, Math.min(1, float32Arr[i]));
        out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      }
      return out;
    }
    const ratio = inputRate / 16000;
    const newLen = Math.floor(float32Arr.length / ratio);
    const out = new Int16Array(newLen);
    for (let i = 0; i < newLen; i++) {
      const start = Math.floor(i * ratio);
      const end = Math.min(float32Arr.length, Math.floor((i + 1) * ratio));
      let sum = 0;
      let count = 0;
      for (let j = start; j < end; j++) {
        sum += float32Arr[j];
        count++;
      }
      const sample = count > 0 ? sum / count : 0;
      const clamped = Math.max(-1, Math.min(1, sample));
      out[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    }
    return out;
  }

  // --- 24 kHz PCM playback + Barge-in cancellation ---
  function stopOutputAudio() {
    if (hasNativeVoiceBridge() && typeof window.AndroidVoice.stopPcmPlayback === "function") {
      try { window.AndroidVoice.stopPcmPlayback(); } catch (_e) {}
    }
    activeSources.forEach((src) => {
      try { src.stop(); } catch (_e) {}
      try { src.disconnect(); } catch (_e) {}
    });
    activeSources = [];
    if (playCtx) {
      nextPlayTime = playCtx.currentTime;
    } else {
      nextPlayTime = 0;
    }
  }

  function playPcm24kBase64(b64) {
    if (!b64) return;
    if (hasNativeVoiceBridge() && typeof window.AndroidVoice.playPcm24k === "function") {
      window.AndroidVoice.playPcm24k(b64);
      return;
    }
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    if (!playCtx) {
      playCtx = new AudioCtx({ sampleRate: 24000 });
      nextPlayTime = playCtx.currentTime;
    }
    if (playCtx.state === "suspended") {
      playCtx.resume().catch(() => {});
    }

    const int16 = base64ToInt16(b64);
    const float32 = new Float32Array(int16.length);
    for (let i = 0; i < int16.length; i++) {
      float32[i] = int16[i] / 32768;
    }
    const buffer = playCtx.createBuffer(1, float32.length, 24000);
    buffer.copyToChannel(float32, 0);

    const src = playCtx.createBufferSource();
    src.buffer = buffer;
    src.connect(playCtx.destination);
    const startAt = Math.max(playCtx.currentTime, nextPlayTime);
    src.start(startAt);
    nextPlayTime = startAt + buffer.duration;
    activeSources.push(src);
    src.onended = () => {
      activeSources = activeSources.filter((s) => s !== src);
    };
  }

  // --- 16 kHz PCM Mic Streaming ---
  function sendPcm16kChunk(b64) {
    if (!liveWs || liveWs.readyState !== WebSocket.OPEN || !liveSetupDone) return;
    liveWs.send(JSON.stringify({
      realtimeInput: {
        mediaChunks: [{ mimeType: "audio/pcm;rate=16000", data: b64 }],
      },
    }));
  }

  window.__vcOnNativeMicChunk = function (b64) {
    sendPcm16kChunk(b64);
  };

  async function startPcmMicCapture() {
    if (hasNativeVoiceBridge() && typeof window.AndroidVoice.startPcmCapture === "function") {
      const started = window.AndroidVoice.startPcmCapture();
      if (started) return true;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      return false;
    }
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return false;
    try {
      micStream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
      });
      micCtx = new AudioCtx({ sampleRate: 16000 });
      const source = micCtx.createMediaStreamSource(micStream);
      micProc = micCtx.createScriptProcessor(2048, 1, 1);
      micProc.onaudioprocess = (e) => {
        const inputData = e.inputBuffer.getChannelData(0);
        const pcm16 = downsampleTo16kInt16(inputData, micCtx.sampleRate);
        sendPcm16kChunk(int16ToBase64(pcm16));
      };
      source.connect(micProc);
      micProc.connect(micCtx.destination);
      return true;
    } catch (_err) {
      return false;
    }
  }

  function stopPcmMicCapture() {
    if (hasNativeVoiceBridge() && typeof window.AndroidVoice.stopPcmCapture === "function") {
      try { window.AndroidVoice.stopPcmCapture(); } catch (_e) {}
    }
    if (micProc) {
      try { micProc.disconnect(); } catch (_e) {}
      micProc = null;
    }
    if (micCtx) {
      try { micCtx.close(); } catch (_e) {}
      micCtx = null;
    }
    if (micStream) {
      micStream.getTracks().forEach((t) => t.stop());
      micStream = null;
    }
  }

  // --- Gemini Live Tool Calling Handler ---
  async function executeToolCall(fnCall) {
    const name = fnCall.name;
    const args = fnCall.args || {};

    if (name === "get_locations") {
      const cfg = await loadVoiceConfig(true);
      return {
        ok: true,
        logged_in: cfg ? cfg.logged_in : false,
        approved: cfg ? cfg.approved : false,
        locations: cfg && cfg.locations ? cfg.locations.map((l) => l.name) : [],
      };
    }

    if (name === "quote_ride") {
      const pickup = args.pickup || draftState.pickup;
      const drop = args.drop || draftState.drop;
      const vehicleType = args.vehicle_type || draftState.vehicle_type || "";
      if (!vehicleType) {
        return {
          ok: false,
          needs_vehicle: true,
          message: "Ask the rider to choose a vehicle type first: Bike, Auto, or Car (బైక్, ఆటో, లేదా కారు).",
        };
      }
      return await requestQuote(pickup, drop, vehicleType);
    }

    if (name === "send_booking_otp") {
      return await sendBookingOtp();
    }

    if (name === "open_video_recorder") {
      const res = await startInlineVideoCapture();
      return {
        ok: res.ok,
        video_path: draftState.video_path || null,
        message: res.ok
          ? "Inline pre-ride camera recorder opened in the Ride Draft card."
          : res.error || "Could not open camera.",
      };
    }

    if (name === "confirm_ride_booking") {
      return await confirmRideBooking({
        pickup: args.pickup,
        drop: args.drop,
        vehicle_type: args.vehicle_type,
        otp: args.otp,
      });
    }

    return { ok: false, error: `Unknown tool: ${name}` };
  }

  async function handleLiveMessage(rawPayload) {
    let msg;
    try {
      let txt;
      if (typeof rawPayload === "string") {
        txt = rawPayload;
      } else if (rawPayload instanceof ArrayBuffer) {
        txt = new TextDecoder().decode(rawPayload);
      } else {
        txt = await rawPayload.text();
      }
      msg = JSON.parse(txt);
    } catch (_e) {
      return;
    }

    if (msg.setupComplete) {
      liveSetupDone = true;
      liveConnectedOnce = true;
      const micOk = await startPcmMicCapture();
      if (!micOk) {
        enterFallbackMode("Microphone unavailable for Web Audio; switching to device voice.");
        return;
      }
      setStatus("live", "Live Voice listening (EN / తెలుగు)...", "listening");
      return;
    }

    if (msg.toolCall && Array.isArray(msg.toolCall.functionCalls)) {
      const responses = [];
      for (const call of msg.toolCall.functionCalls) {
        const output = await executeToolCall(call);
        responses.push({
          id: call.id,
          name: call.name,
          response: { output },
        });
      }
      if (liveWs && liveWs.readyState === WebSocket.OPEN) {
        liveWs.send(JSON.stringify({ toolResponse: { functionResponses: responses } }));
      }
      return;
    }

    const sc = msg.serverContent;
    if (!sc) return;

    if (sc.interrupted) {
      stopOutputAudio();
      finalizeTurnBubbles();
      setStatus("live", "Listening (interrupted)...", "listening");
      return;
    }

    if (sc.inputTranscription && sc.inputTranscription.text) {
      appendTranscript("user", sc.inputTranscription.text);
    }
    if (sc.outputTranscription && sc.outputTranscription.text) {
      sawOutputTranscriptionThisTurn = true;
      appendTranscript("bot", sc.outputTranscription.text);
    }

    if (sc.modelTurn && Array.isArray(sc.modelTurn.parts)) {
      for (const part of sc.modelTurn.parts) {
        if (part.text && !part.thought && !sawOutputTranscriptionThisTurn) {
          appendTranscript("bot", part.text);
        }
        if (part.inlineData && part.inlineData.data && String(part.inlineData.mimeType || "").startsWith("audio/pcm")) {
          setStatus("live", "Assistant speaking (speak anytime to interrupt)...", "speaking");
          playPcm24kBase64(part.inlineData.data);
        }
      }
    }

    if (sc.turnComplete) {
      finalizeTurnBubbles();
      if (voiceActive && activeMode === "live") {
        setStatus("live", "Live Voice listening (EN / తెలుగు)...", "listening");
      }
    }
  }

  async function startGeminiLiveVoice() {
    await loadVoiceConfig();
    setStatus("live", "Connecting Gemini Live Voice...", "");

    let tokenData;
    try {
      const res = await fetch("/api/voice/token", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ language: getLang() }),
      });
      tokenData = await res.json();
      if (!res.ok || !tokenData.ok) {
        await enterFallbackMode(tokenData.error || "Using Ollama + device speech.");
        return;
      }
    } catch (_err) {
      await enterFallbackMode("Could not reach token service; using Ollama fallback.");
      return;
    }

    liveSetupDone = false;
    liveConnectedOnce = false;
    try {
      liveWs = new WebSocket(tokenData.ws_url);
    } catch (_err) {
      await enterFallbackMode("WebSocket unavailable; using Ollama fallback.");
      return;
    }

    liveWs.onopen = () => {
      const modelResource = tokenData.model.startsWith("models/")
        ? tokenData.model
        : `models/${tokenData.model}`;
      liveWs.send(JSON.stringify({
        setup: {
          model: modelResource,
          generationConfig: {
            responseModalities: ["AUDIO"],
          },
          inputAudioTranscription: {},
          outputAudioTranscription: {},
          systemInstruction: {
            parts: [{ text: tokenData.system_instruction }],
          },
          tools: tokenData.tools,
        },
      }));
    };

    liveWs.onmessage = (event) => {
      handleLiveMessage(event.data);
    };

    liveWs.onerror = () => {
      if (voiceActive) {
        enterFallbackMode("Gemini Live connection error; switched to Ollama voice.");
      }
    };

    liveWs.onclose = (ev) => {
      stopPcmMicCapture();
      stopOutputAudio();
      if (voiceActive && activeMode === "live") {
        const reason = ev && ev.code === 1008
          ? "Gemini quota/policy limit hit; switched to Ollama voice."
          : "Gemini Live disconnected; switched to Ollama voice.";
        enterFallbackMode(reason);
      }
    };
  }

  // --- Automatic Fallback: Mobile/Web STT -> /api/voice/ollama-assist -> TTS ---
  function stopFallbackSpeech() {
    if (hasNativeVoiceBridge()) {
      try { window.AndroidVoice.stopStt(); } catch (_e) {}
      try { window.AndroidVoice.stopTts(); } catch (_e) {}
    }
    if (webRecognition) {
      try { webRecognition.abort(); } catch (_e) {}
      webRecognition = null;
    }
    if (window.speechSynthesis) {
      try { window.speechSynthesis.cancel(); } catch (_e) {}
    }
  }

  function speakFallbackText(text, ttsLang) {
    return new Promise((resolve) => {
      if (!text) {
        resolve();
        return;
      }
      setStatus("fallback", `Speaking (${ttsLang})...`, "speaking");
      if (hasNativeVoiceBridge() && typeof window.AndroidVoice.speakTts === "function") {
        window.__vcOnNativeTtsDone = () => {
          window.__vcOnNativeTtsDone = null;
          resolve();
        };
        window.AndroidVoice.speakTts(text, ttsLang || "en-IN");
        setTimeout(() => {
          if (window.__vcOnNativeTtsDone) {
            window.__vcOnNativeTtsDone = null;
            resolve();
          }
        }, 12000);
        return;
      }
      if (window.speechSynthesis) {
        const utter = new SpeechSynthesisUtterance(text);
        utter.lang = ttsLang || "en-IN";
        utter.onend = () => resolve();
        utter.onerror = () => resolve();
        window.speechSynthesis.cancel();
        window.speechSynthesis.speak(utter);
        return;
      }
      resolve();
    });
  }

  async function processFallbackTranscript(transcript) {
    const clean = (transcript || "").trim();
    if (!clean || fallbackBusy) return;
    fallbackBusy = true;
    addMessage(clean, "user");
    setStatus("fallback", "Thinking (Ollama)...", "");

    try {
      const res = await fetch("/api/voice/ollama-assist", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message: clean,
          language: getLang(),
          draft: {
            pickup: draftState.pickup,
            drop: draftState.drop,
            vehicle_type: draftState.vehicle_type,
            otp: draftOtpInput ? draftOtpInput.value : draftState.otp,
          },
        }),
      });
      const data = await res.json();
      if (data.ok) {
        if (data.language) lastResolvedLang = data.language;
        if (data.draft) {
          if (data.draft.pickup) draftState.pickup = data.draft.pickup;
          if (data.draft.drop) draftState.drop = data.draft.drop;
          if (data.draft.vehicle_type !== undefined) draftState.vehicle_type = data.draft.vehicle_type;
          if (data.draft.otp) draftState.otp = data.draft.otp;
          draftState.fare = data.draft.fare != null ? data.draft.fare : null;
          if (data.quote && data.quote.all_fares) draftState.all_fares = data.quote.all_fares;
          if (data.draft.distance_km != null) draftState.distance_km = data.draft.distance_km;
          if (data.draft.duration_min != null) draftState.duration_min = data.draft.duration_min;
          if (draftState.pickup || draftState.drop) showDraftCard(true);
          syncDraftUi();
        }
        if (data.suggested_action === "open_video_recorder") {
          await startInlineVideoCapture();
        } else if (data.suggested_action === "send_otp") {
          await sendBookingOtp();
        } else if (data.suggested_action === "confirm_booking") {
          const currentOtp = (draftOtpInput ? draftOtpInput.value : draftState.otp || "").replace(/\D/g, "");
          if (draftState.video_path && currentOtp.length === 6) {
            const booked = await confirmRideBooking({ otp: currentOtp });
            if (booked && booked.ok) {
              const confirmReply = data.language === "te"
                ? `మీ రైడ్ బుక్ అయింది! రైడ్ ఐడీ ${booked.ride_code}, ఛార్జీ ₹${booked.fare}.`
                : `Your ride is confirmed! Ride ID ${booked.ride_code}, fare ₹${booked.fare}.`;
              await speakFallbackText(confirmReply, data.tts_lang);
              return;
            }
          } else if (!draftState.video_path) {
            await startInlineVideoCapture();
          }
        }
        addMessage(data.reply, "bot");
        await speakFallbackText(data.reply, data.tts_lang);
      } else {
        addMessage(data.error || "Could not process voice request.", "bot");
      }
    } catch (_err) {
      addMessage("Fallback assistant could not reach server.", "bot");
    } finally {
      fallbackBusy = false;
      if (voiceActive && activeMode === "fallback") {
        listenFallbackTurn();
      }
    }
  }

  function listenFallbackTurn() {
    if (!voiceActive || activeMode !== "fallback" || fallbackBusy) return;
    const pref = getLang();
    const sttLang = pref === "te" || (pref === "auto" && lastResolvedLang === "te") ? "te-IN" : "en-IN";
    setStatus("fallback", `Fallback Voice listening (${sttLang})...`, "listening");

    if (hasNativeVoiceBridge() && typeof window.AndroidVoice.startStt === "function") {
      window.__vcOnNativeSttResult = (txt) => {
        window.__vcOnNativeSttResult = null;
        window.__vcOnNativeSttError = null;
        processFallbackTranscript(txt);
      };
      window.__vcOnNativeSttError = (_err) => {
        window.__vcOnNativeSttResult = null;
        window.__vcOnNativeSttError = null;
        if (voiceActive && activeMode === "fallback") {
          setStatus("fallback", "Tap Voice or type below (STT idle)", "");
        }
      };
      window.AndroidVoice.startStt(sttLang);
      return;
    }

    const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (SpeechRec) {
      webRecognition = new SpeechRec();
      webRecognition.lang = sttLang;
      webRecognition.interimResults = false;
      webRecognition.maxAlternatives = 1;
      webRecognition.onresult = (ev) => {
        const txt = ev.results && ev.results[0] && ev.results[0][0] ? ev.results[0][0].transcript : "";
        processFallbackTranscript(txt);
      };
      webRecognition.onerror = () => {
        if (voiceActive && activeMode === "fallback") {
          setStatus("fallback", "Speech recognition unavailable; type below.", "");
        }
      };
      webRecognition.start();
      return;
    }

    setStatus("fallback", "Device speech unavailable; type in box below.", "");
  }

  async function enterFallbackMode(reason) {
    if (liveWs) {
      try { liveWs.close(); } catch (_e) {}
      liveWs = null;
    }
    liveSetupDone = false;
    stopPcmMicCapture();
    stopOutputAudio();
    await loadVoiceConfig();
    if (!voiceActive) return;

    setStatus("fallback", reason || "Fallback Voice (Ollama + Speech)", "listening");
    if (reason) addMessage(reason, "bot");
    listenFallbackTurn();
  }

  const MIC_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true"><path fill="currentColor" d="M12 14a3 3 0 0 0 3-3V5a3 3 0 0 0-6 0v6a3 3 0 0 0 3 3Zm5-3a1 1 0 1 0-2 0 3 3 0 0 1-6 0 1 1 0 1 0-2 0 5 5 0 0 0 4 4.9V19H9a1 1 0 1 0 0 2h6a1 1 0 1 0 0-2h-2v-3.1A5 5 0 0 0 17 11Z"/></svg>';

  function updateVoiceButtonState(active) {
    if (voiceBtn) {
      voiceBtn.classList.toggle("active", active);
      voiceBtn.innerHTML = active ? "<span>⏹ Stop</span>" : `${MIC_SVG}<span>Voice</span>`;
    }
    if (fabMicBtn) {
      fabMicBtn.classList.toggle("active", active);
    }
  }

  function stopVoiceAssistant() {
    voiceActive = false;
    updateVoiceButtonState(false);
    if (liveWs) {
      try { liveWs.close(); } catch (_e) {}
      liveWs = null;
    }
    liveSetupDone = false;
    stopPcmMicCapture();
    stopOutputAudio();
    stopFallbackSpeech();
    finalizeTurnBubbles();
    setStatus("text", "Text mode", "");
  }

  async function startVoiceAssistant() {
    panel.classList.add("open");
    voiceActive = true;
    updateVoiceButtonState(true);
    await startGeminiLiveVoice();
  }

  if (voiceBtn) {
    voiceBtn.addEventListener("click", () => {
      if (voiceActive) {
        stopVoiceAssistant();
      } else {
        startVoiceAssistant();
      }
    });
  }

  if (fabMicBtn) {
    fabMicBtn.addEventListener("click", () => {
      if (voiceActive) {
        stopVoiceAssistant();
      } else {
        startVoiceAssistant();
      }
    });
  }

  toggle.addEventListener("click", () => {
    panel.classList.toggle("open");
    if (panel.classList.contains("open")) {
      loadVoiceConfig();
      if (voiceBar) voiceBar.hidden = false;
    }
  });

  closeBtn.addEventListener("click", () => {
    panel.classList.remove("open");
    if (voiceActive) stopVoiceAssistant();
  });

  function looksLikeBookingIntent(txt) {
    return /\b(book|ride|cab|quote|fare|price|otp|auto|bike|car|from|to)\b|బుక్|రైడ్|క్యాబ్|ధర|ఓటీపీ|ఓటిపి|నుండి|నుంచి|వరకు|బైక్|ఆటో|కారు/i.test(txt || "");
  }

  // Existing text chat (Ollama llama3.2) + optional language & in-app booking support
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (!text) return;

    // Route ride-booking / quote / Telugu booking messages through ollama-assist so Ride Draft opens & books in-app
    if (activeMode === "fallback" || (draftCard && !draftCard.hidden) || looksLikeBookingIntent(text)) {
      input.value = "";
      await processFallbackTranscript(text);
      return;
    }

    addMessage(text, "user");
    input.value = "";
    const thinking = addMessage("Thinking...", "bot");

    try {
      const res = await fetch("/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: text, language: getLang() }),
      });
      const data = await res.json();
      thinking.textContent = data.reply;
    } catch (_err) {
      thinking.textContent = "Sorry, something went wrong reaching the assistant.";
    }
  });
});
