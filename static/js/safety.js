/**
 * Cabour / Vijayawada Cabs — SOS & Passenger Safety Frontend Controller
 */
window.VC_Safety = window.VC_Safety || {};

(function () {
  let sosTimer = null;
  let sosSecondsRemaining = 5;
  let activeSosRideId = null;
  let sosSubmitting = false;
  let lastPromptedEventId = null;

  function setFeedback(elId, msg, isError) {
    const el = document.getElementById(elId);
    if (!el) return;
    el.textContent = msg || "";
    el.style.display = msg ? "block" : "none";
    el.style.padding = msg ? "10px 14px" : "0";
    el.style.borderRadius = "8px";
    el.style.background = isError ? "#fef2f2" : "#f0fdf4";
    el.style.border = isError ? "1px solid #fecaca" : "1px solid #bbf7d0";
    el.style.color = isError ? "#b91c1c" : "#166534";
  }

  function setTriggerNowDisabled(disabled) {
    const btn = document.getElementById("sos-trigger-now-btn");
    if (btn) {
      btn.disabled = disabled;
      btn.textContent = disabled ? "SENDING SOS..." : "ACTIVATE NOW";
    }
  }

  // --------------------------------------------------------------------------
  // SOS 5-SECOND COUNTDOWN & ACTIVATION
  // --------------------------------------------------------------------------
  VC_Safety.openSOSModal = function (rideId) {
    if (!rideId || sosSubmitting) return;
    const modal = document.getElementById("sos-countdown-modal");
    if (!modal) return;

    // Prevent restarting countdown if already open for the same ride
    if (modal.style.display === "flex" && sosTimer) {
      return;
    }

    activeSosRideId = rideId;
    const circle = document.getElementById("sos-timer-circle");
    const secSpan = document.getElementById("sos-countdown-seconds");

    modal.style.display = "flex";
    setTriggerNowDisabled(false);
    sosSecondsRemaining = 5;
    if (circle) circle.textContent = "5";
    if (secSpan) secSpan.textContent = "5";

    if (sosTimer) clearInterval(sosTimer);

    sosTimer = setInterval(() => {
      sosSecondsRemaining--;
      if (circle) circle.textContent = String(Math.max(0, sosSecondsRemaining));
      if (secSpan) secSpan.textContent = String(Math.max(0, sosSecondsRemaining));

      if (sosSecondsRemaining <= 0) {
        clearInterval(sosTimer);
        sosTimer = null;
        VC_Safety.confirmSOSNow(rideId);
      }
    }, 1000);
  };

  VC_Safety.cancelSOSCountdown = function () {
    if (sosTimer) {
      clearInterval(sosTimer);
      sosTimer = null;
    }
    sosSubmitting = false;
    setTriggerNowDisabled(false);
    const modal = document.getElementById("sos-countdown-modal");
    if (modal) modal.style.display = "none";

    if (activeSosRideId) {
      fetch(`/api/rides/${activeSosRideId}/sos/cancel-countdown`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
      }).catch(() => {});
    }
    setFeedback("safety-action-feedback", "SOS countdown cancelled. No emergency alert was sent.", false);
  };

  VC_Safety.confirmSOSNow = function (rideId) {
    const targetRideId = rideId || activeSosRideId;
    if (!targetRideId || sosSubmitting) return;

    sosSubmitting = true;
    setTriggerNowDisabled(true);

    if (sosTimer) {
      clearInterval(sosTimer);
      sosTimer = null;
    }
    const modal = document.getElementById("sos-countdown-modal");
    if (modal) modal.style.display = "none";

    if (navigator.geolocation) {
      navigator.geolocation.getCurrentPosition(
        (pos) => sendSOSToServer(targetRideId, pos.coords.latitude, pos.coords.longitude),
        () => sendSOSToServer(targetRideId, null, null),
        { enableHighAccuracy: true, timeout: 3000 }
      );
    } else {
      sendSOSToServer(targetRideId, null, null);
    }
  };

  function sendSOSToServer(rideId, lat, lng) {
    fetch(`/api/rides/${rideId}/sos`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ lat: lat, lng: lng }),
    })
      .then((r) => r.json())
      .then((data) => {
        if (data.ok) {
          setFeedback("safety-action-feedback", data.message || "Emergency SOS Activated!", Boolean(data.email_warning));
          if (data.safety) VC_Safety.updateSafetyUI(data.safety);
        } else {
          setFeedback("safety-action-feedback", data.error || "Could not activate SOS.", true);
        }
      })
      .catch((err) => {
        setFeedback("safety-action-feedback", "SOS network error: " + err.message + ". Call 112 or 100 directly.", true);
      })
      .finally(() => {
        sosSubmitting = false;
        setTriggerNowDisabled(false);
      });
  }

  VC_Safety.resolveSOS = function (rideId) {
    const noteInput = document.getElementById("sos-resolution-note-input");
    const note = noteInput ? noteInput.value.trim() : "Situation handled and resolved.";
    if (!confirm("Confirm that the emergency is handled and resolve this SOS alert?")) {
      return;
    }
    fetch(`/api/rides/${rideId}/sos/resolve`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ resolution_note: note }),
    })
      .then((r) => r.json())
      .then((data) => {
        if (data.ok) {
          setFeedback("safety-action-feedback", data.message || "SOS resolved.", false);
          if (data.safety) VC_Safety.updateSafetyUI(data.safety);
        } else {
          setFeedback("safety-action-feedback", data.error || "Could not resolve SOS.", true);
        }
      })
      .catch((err) => setFeedback("safety-action-feedback", "Error resolving SOS: " + err.message, true));
  };

  // --------------------------------------------------------------------------
  // RIDER UNEXPECTED-STOP RESPONSE (I'M SAFE / NEED HELP / SOS)
  // --------------------------------------------------------------------------
  VC_Safety.submitRiderStopResponse = function (rideId, responseChoice) {
    const modal = document.getElementById("unexpected-stop-modal");
    const eventIdInput = document.getElementById("modal-event-id");
    const eventId = eventIdInput ? eventIdInput.value : null;

    if (!eventId) {
      if (modal) modal.style.display = "none";
      return;
    }
    if (modal) modal.style.display = "none";

    fetch(`/api/rides/${rideId}/unexpected-stop/${eventId}/response`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ response: responseChoice }),
    })
      .then((r) => r.json())
      .then((data) => {
        if (data.ok) {
          setFeedback("safety-action-feedback", data.message, false);
          if (data.safety) VC_Safety.updateSafetyUI(data.safety);
        } else {
          setFeedback("safety-action-feedback", data.error || "Could not submit response.", true);
        }
      })
      .catch((err) => setFeedback("safety-action-feedback", "Network error: " + err.message, true));
  };

  // --------------------------------------------------------------------------
  // CAPTAIN STOP REASON SUBMISSION
  // --------------------------------------------------------------------------
  VC_Safety.submitCaptainStopReason = function (rideId) {
    const select = document.getElementById("captain-stop-reason-select");
    const detailsEl = document.getElementById("captain-stop-reason-details");
    const statusSpan = document.getElementById("captain-reason-status");
    const reason = select ? select.value : "";
    const details = detailsEl ? detailsEl.value.trim() : "";

    if (!reason) {
      if (statusSpan) statusSpan.textContent = "Please select a stop reason.";
      return;
    }

    fetch(`/api/rides/${rideId}/safety-status`)
      .then((r) => r.json())
      .then((data) => {
        if (data.ok && data.safety && data.safety.active_stop) {
          const eventId = data.safety.active_stop.id;
          return fetch(`/api/rides/${rideId}/unexpected-stop/${eventId}/reason`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reason: reason, details: details }),
          });
        }
        throw new Error("No active unexpected stop event found.");
      })
      .then((r) => r.json())
      .then((res) => {
        if (res.ok) {
          if (statusSpan) statusSpan.textContent = "Reason saved and shared ✓";
          if (res.safety) VC_Safety.updateSafetyUI(res.safety);
        } else if (statusSpan) {
          statusSpan.textContent = res.error || "Could not save reason.";
        }
      })
      .catch((err) => {
        if (statusSpan) statusSpan.textContent = err.message || "Could not save reason.";
      });
  };

  // --------------------------------------------------------------------------
  // UI SYNCHRONIZATION
  // --------------------------------------------------------------------------
  VC_Safety.updateSafetyUI = function (safety) {
    if (!safety) return;

    const badge = document.getElementById("safety-badge") || document.getElementById("captain-safety-badge");
    if (badge) {
      badge.textContent = safety.safety_label;
      badge.className = "safety-badge " + (safety.badge_class || "");
    }

    const gpsBadge = document.getElementById("gps-freshness-badge");
    if (gpsBadge) {
      gpsBadge.textContent = safety.gps_label || ("GPS: " + (safety.gps_status || "unknown"));
      gpsBadge.className = "gps-badge " + (safety.gps_status || "unavailable");
    }

    const sosBanner = document.getElementById("sos-active-banner") || document.getElementById("captain-sos-banner");
    if (sosBanner) {
      sosBanner.style.display = safety.sos_active ? "block" : "none";
    }

    const sosStatusChip = document.getElementById("sos-status-pill");
    if (sosStatusChip && safety.sos_status) {
      sosStatusChip.textContent = "SOS Status: " + safety.sos_status.toUpperCase();
    }

    const sosMeta = document.getElementById("sos-active-meta");
    if (sosMeta && safety.sos_active) {
      const by = safety.sos_triggered_by ? safety.sos_triggered_by.toUpperCase() : "PARTICIPANT";
      const at = safety.sos_triggered_at || "just now";
      const locText = safety.location_display || "Location unavailable";
      sosMeta.textContent = `Triggered by ${by} at ${at} · Location: ${locText}`;
    }

    const sosMapLink = document.getElementById("sos-gmaps-link");
    if (sosMapLink) {
      if (safety.google_maps_url) {
        sosMapLink.href = safety.google_maps_url;
        sosMapLink.style.display = "inline-block";
      } else {
        sosMapLink.style.display = "none";
      }
    }

    const stopBanner = document.getElementById("stop-active-banner");
    if (stopBanner) {
      const showStop = safety.safety_code === "UNEXPECTED_STOP" && !safety.sos_active;
      stopBanner.style.display = showStop ? "block" : "none";
    }

    const capStopNotice = document.getElementById("captain-stop-notice");
    if (capStopNotice) {
      const showCapStop = Boolean(safety.active_stop) && !safety.sos_active;
      capStopNotice.style.display = showCapStop ? "block" : "none";
    }

    const needHelpBanner = document.getElementById("need-help-banner");
    if (needHelpBanner) {
      needHelpBanner.style.display = safety.safety_code === "NEED_HELP" && !safety.sos_active ? "block" : "none";
    }

    const confirmedSafeBanner = document.getElementById("confirmed-safe-banner");
    if (confirmedSafeBanner) {
      confirmedSafeBanner.style.display = safety.safety_code === "PASSENGER_CONFIRMED_SAFE" && !safety.sos_active ? "block" : "none";
    }

    const reasonBanner = document.getElementById("captain-reason-banner");
    const reasonText = document.getElementById("captain-reason-display-text");
    if (reasonBanner && reasonText) {
      if (safety.active_stop && safety.active_stop.captain_reason) {
        let txt = safety.active_stop.captain_reason;
        if (safety.active_stop.captain_reason_details) {
          txt += " — " + safety.active_stop.captain_reason_details;
        }
        reasonText.textContent = txt;
        reasonBanner.style.display = "block";
      } else {
        reasonBanner.style.display = "none";
      }
    }

    const modalReasonBox = document.getElementById("modal-captain-reason");
    if (modalReasonBox) {
      if (safety.active_stop && safety.active_stop.captain_reason) {
        modalReasonBox.textContent =
          "Captain note: " +
          safety.active_stop.captain_reason +
          (safety.active_stop.captain_reason_details ? " (" + safety.active_stop.captain_reason_details + ")" : "");
        modalReasonBox.style.display = "block";
      } else {
        modalReasonBox.style.display = "none";
      }
    }
  };

  // --------------------------------------------------------------------------
  // POLLING MONITORS
  // --------------------------------------------------------------------------
  VC_Safety.startRiderSafetyMonitor = function (opts) {
    const rideId = opts.rideId;
    const intervalMs = opts.intervalMs || 4000;

    async function tick() {
      try {
        const resp = await fetch(`/api/rides/${rideId}/safety-status`);
        const data = await resp.json();
        if (data.ok && data.safety) {
          const safety = data.safety;
          VC_Safety.updateSafetyUI(safety);

          const modal = document.getElementById("unexpected-stop-modal");
          if (modal && safety.safety_code === "UNEXPECTED_STOP" && safety.active_stop) {
            const eventId = safety.active_stop.id;
            if (lastPromptedEventId !== eventId && !safety.active_stop.rider_response) {
              const durSpan = document.getElementById("modal-stop-duration");
              const idInput = document.getElementById("modal-event-id");
              if (durSpan) durSpan.textContent = safety.active_stop.duration_formatted || "15+ minutes";
              if (idInput) idInput.value = eventId;
              modal.style.display = "flex";
              lastPromptedEventId = eventId;
            }
          } else if (modal && safety.safety_code !== "UNEXPECTED_STOP") {
            modal.style.display = "none";
          }
        }
      } catch (_) {}
      setTimeout(tick, intervalMs);
    }
    tick();
  };

  VC_Safety.startCaptainSafetyMonitor = function (opts) {
    const rideId = opts.rideId;
    const intervalMs = opts.intervalMs || 4000;

    async function tick() {
      try {
        const resp = await fetch(`/api/rides/${rideId}/safety-status`);
        const data = await resp.json();
        if (data.ok && data.safety) {
          VC_Safety.updateSafetyUI(data.safety);
        }
      } catch (_) {}
      setTimeout(tick, intervalMs);
    }
    tick();
  };
})();
