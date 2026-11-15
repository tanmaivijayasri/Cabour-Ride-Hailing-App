document.addEventListener('DOMContentLoaded', () => {
  const config = window.OTP_CONFIG || {};
  const resendBtn = document.getElementById('resend-btn');
  const timerSpan = document.getElementById('cooldown-timer');
  const alertBox = document.getElementById('ajax-alert');
  const devCard = document.getElementById('dev-otp-card');
  const devDisplay = document.getElementById('dev-otp-display');
  const codeInput = document.getElementById('code');

  let countdown = parseInt(config.initialCooldown || 0, 10);
  let timerInterval = null;

  function showAlert(msg, type = 'danger') {
    if (!alertBox) return;
    alertBox.style.display = 'block';
    alertBox.textContent = msg;
    if (type === 'danger') {
      alertBox.style.background = '#fef2f2';
      alertBox.style.color = '#991b1b';
      alertBox.style.border = '1px solid #fecaca';
    } else if (type === 'success') {
      alertBox.style.background = '#f0fdf4';
      alertBox.style.color = '#166534';
      alertBox.style.border = '1px solid #bbf7d0';
    } else {
      alertBox.style.background = '#f0f9ff';
      alertBox.style.color = '#075985';
      alertBox.style.border = '1px solid #bae6fd';
    }
  }

  function updateTimer() {
    if (countdown > 0) {
      if (resendBtn) resendBtn.disabled = true;
      if (timerSpan) timerSpan.textContent = `(Wait ${countdown}s)`;
      countdown--;
    } else {
      if (resendBtn) resendBtn.disabled = false;
      if (timerSpan) timerSpan.textContent = '';
      if (timerInterval) {
        clearInterval(timerInterval);
        timerInterval = null;
      }
    }
  }

  function startCountdown(seconds) {
    if (timerInterval) clearInterval(timerInterval);
    countdown = seconds;
    updateTimer();
    timerInterval = setInterval(updateTimer, 1000);
  }

  if (countdown > 0) {
    startCountdown(countdown);
  }

  // Restrict code input to digits only
  if (codeInput) {
    codeInput.addEventListener('input', (e) => {
      e.target.value = e.target.value.replace(/[^0-9]/g, '').slice(0, 6);
    });
  }

  // Handle Resend button click
  if (resendBtn) {
    resendBtn.addEventListener('click', async (e) => {
      e.preventDefault();
      if (countdown > 0) return;

      resendBtn.disabled = true;
      if (timerSpan) timerSpan.textContent = 'Requesting...';

      try {
        const resp = await fetch('/otp/resend', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'Accept': 'application/json'
          },
          body: JSON.stringify({
            email: config.email,
            purpose: 'email_verify'
          })
        });

        const data = await resp.json();

        if (resp.ok && data.ok) {
          showAlert(data.message || 'New OTP generated.', 'success');
          startCountdown(data.cooldown_seconds || 45);

          if (config.devMode && data.dev_otp) {
            if (devDisplay) devDisplay.textContent = data.dev_otp;
            if (devCard) devCard.style.display = 'block';
          }
          if (codeInput) {
            codeInput.value = '';
            codeInput.focus();
          }
        } else {
          showAlert(data.error || 'Failed to resend OTP.', 'danger');
          if (data.cooldown_remaining) {
            startCountdown(data.cooldown_remaining);
          } else {
            resendBtn.disabled = false;
            if (timerSpan) timerSpan.textContent = '';
          }
        }
      } catch (err) {
        showAlert('Network error while resending OTP. Please try again.', 'danger');
        resendBtn.disabled = false;
        if (timerSpan) timerSpan.textContent = '';
      }
    });
  }
});
