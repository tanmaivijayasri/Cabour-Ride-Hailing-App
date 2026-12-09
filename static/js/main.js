/* ---------------------------------------------------------------------
   Reusable webcam verification-video capture.
   Call VC.setupVideoCapture({ kind, videoId, startId, stopId, statusId, hiddenId })
   - kind matches one of the server's VIDEO_SUBDIRS keys (user_profile,
     captain_profile, ride_pre, captain_accept)
--------------------------------------------------------------------- */
window.VC = window.VC || {};

VC.setupVideoCapture = function (opts) {
  const videoEl = document.getElementById(opts.videoId);
  const startBtn = document.getElementById(opts.startId);
  const stopBtn = document.getElementById(opts.stopId);
  const statusEl = document.getElementById(opts.statusId);
  const hiddenInput = document.getElementById(opts.hiddenId);

  let mediaRecorder, chunks = [], stream;

  stopBtn.disabled = true;

  startBtn.addEventListener("click", async () => {
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: true, audio: true });
      videoEl.srcObject = stream;
      videoEl.muted = true;
      videoEl.play();

      chunks = [];
      mediaRecorder = new MediaRecorder(stream, { mimeType: "video/webm" });
      mediaRecorder.ondataavailable = (e) => { if (e.data.size > 0) chunks.push(e.data); };
      mediaRecorder.onstop = () => uploadClip(opts.kind, chunks, hiddenInput, statusEl, stream);

      mediaRecorder.start();
      statusEl.textContent = "Recording... look at the camera and speak your name.";
      startBtn.disabled = true;
      stopBtn.disabled = false;
    } catch (err) {
      statusEl.textContent = "Camera/mic access denied or unavailable: " + err.message;
    }
  });

  stopBtn.addEventListener("click", () => {
    if (mediaRecorder && mediaRecorder.state !== "inactive") {
      mediaRecorder.stop();
    }
    stopBtn.disabled = true;
  });
};

function uploadClip(kind, chunks, hiddenInput, statusEl, stream) {
  const blob = new Blob(chunks, { type: "video/webm" });
  const form = new FormData();
  form.append("video", blob, "clip.webm");

  statusEl.textContent = "Uploading verification video...";

  fetch(`/upload-video/${kind}`, { method: "POST", body: form })
    .then((r) => r.json())
    .then((data) => {
      if (data.ok) {
        hiddenInput.value = data.path;
        statusEl.textContent = "Video captured and attached ✓ You can now submit.";
      } else {
        statusEl.textContent = "Upload failed: " + (data.error || "unknown error");
      }
    })
    .catch((err) => { statusEl.textContent = "Upload failed: " + err.message; })
    .finally(() => {
      if (stream) stream.getTracks().forEach((t) => t.stop());
      const startBtn = document.querySelector(`#${hiddenInput.id}`)?.closest("form")
        ?.querySelector("button[data-role='rec-start']");
    });
}

/* Simple auto-dismiss for flash messages */
document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".flash").forEach((el, i) => {
    setTimeout(() => { el.style.opacity = "0"; setTimeout(() => el.remove(), 300); }, 6000 + i * 300);
  });
});

/* ---------------------------------------------------------------------
   Lightweight live-location map (OpenStreetMap embed, no API key needed).
--------------------------------------------------------------------- */
VC.mapEmbedUrl = function (lat, lng, deg) {
  deg = deg || 0.006;
  const bbox = [lng - deg, lat - deg, lng + deg, lat + deg].join(",");
  return `https://www.openstreetmap.org/export/embed.html?bbox=${bbox}&layer=mapnik&marker=${lat},${lng}`;
};

VC.renderMap = function (frameId, linkId, lat, lng) {
  const frame = document.getElementById(frameId);
  if (frame) frame.src = VC.mapEmbedUrl(lat, lng);
  const link = document.getElementById(linkId);
  if (link) link.href = `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lng}#map=16/${lat}/${lng}`;
};

/* Poll a JSON endpoint returning {visible, lat, lng, updated_at, status}
   and keep a map + status line fresh. Used by the guardian tracking page
   and the rider's own live-location page. */
VC.pollLiveLocation = function (opts) {
  const frameId = opts.frameId, linkId = opts.linkId, statusId = opts.statusId;
  const statusEl = document.getElementById(statusId);

  async function tick() {
    try {
      const res = await fetch(opts.url);
      const data = await res.json();
      if (data.visible) {
        VC.renderMap(frameId, linkId, data.lat, data.lng);
        const gpsText = data.gps_status ? ` · GPS: ${data.gps_status.toUpperCase()}` : "";
        statusEl.textContent = `Live — last updated ${data.updated_at || "just now"}${gpsText}`;
      } else {
        const gpsText = data.gps_status ? ` (GPS: ${data.gps_status.toUpperCase()})` : "";
        statusEl.textContent = `Live location isn't available right now${gpsText}.`;
      }
      if (data.safety && window.VC_Safety) {
        window.VC_Safety.updateSafetyUI(data.safety);
      }
      if (data.status === "completed" && !opts.keepPollingAfterComplete) {
        return; // stop polling once the ride is over
      }
    } catch (err) {
      statusEl.textContent = "Couldn't refresh location.";
    }
    setTimeout(tick, opts.intervalMs || 8000);
  }
  tick();
};

/* Captain's browser: push its own GPS position for a ride repeatedly while
   it's accepted/ongoing, using the browser Geolocation API. */
VC.startCaptainLiveShare = function (rideId, statusId) {
  const statusEl = document.getElementById(statusId);
  if (!navigator.geolocation) {
    if (statusEl) statusEl.textContent = "This browser doesn't support location sharing.";
    return;
  }

  function push(position) {
    const { latitude, longitude } = position.coords;
    fetch(`/captain/rides/${rideId}/live`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ lat: latitude, lng: longitude }),
    })
      .then((r) => r.json())
      .then((data) => {
        if (statusEl) {
          statusEl.textContent = data.ok
            ? "Sharing your live location with the rider ✓"
            : "Could not update location: " + (data.error || "unknown error");
        }
      })
      .catch(() => { if (statusEl) statusEl.textContent = "Could not reach the server to update location."; });
  }

  function onError(err) {
    if (statusEl) statusEl.textContent = "Location access denied or unavailable: " + err.message;
  }

  navigator.geolocation.getCurrentPosition(push, onError);
  navigator.geolocation.watchPosition(push, onError, { enableHighAccuracy: true, maximumAge: 5000 });
};
