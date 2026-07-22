/* Progressive enhancement only.
   Every interaction below already works as a plain form POST — this file just
   removes the page reload. If it fails to load, or JavaScript is off, the
   simulator behaves identically, only with full-page navigation. */

(function () {
  "use strict";

  /* --- Live elapsed timer ------------------------------------------------ */
  var elapsed = document.getElementById("elapsed");
  if (elapsed && elapsed.dataset.start) {
    // Timestamps are stored UTC without a zone marker; make that explicit
    // before parsing or browsers east of Greenwich show negative minutes.
    var started = new Date(elapsed.dataset.start.replace(" ", "T") + "Z");
    var target = elapsed.closest(".timer");
    var tick = function () {
      var mins = Math.max(0, Math.floor((Date.now() - started) / 60000));
      elapsed.textContent = mins + "m";
      if (target && mins > 0 && target.dataset.limit &&
          mins > parseInt(target.dataset.limit, 10)) {
        target.classList.add("over");
      }
    };
    tick();
    setInterval(tick, 15000);
  }

  /* --- Admin-center actions --------------------------------------------- */
  var resultBox = document.getElementById("action-result");
  if (resultBox) {
    document.querySelectorAll("form.action").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        var button = form.querySelector("button");
        var original = button.textContent;
        button.disabled = true;
        button.textContent = "Running…";

        fetch(form.action, {
          method: "POST",
          headers: { "X-Requested-With": "fetch" },
          body: new URLSearchParams(new FormData(form)),
        })
          .then(function (response) { return response.json(); })
          .then(function (data) {
            var banner = data.message
              ? '<div class="alert info">' + escapeHtml(data.message) + "</div>"
              : "";
            resultBox.innerHTML = banner + (data.html || "");
            resultBox.scrollIntoView({ behavior: "smooth", block: "start" });
            markRun(form);
          })
          .catch(function () {
            // Anything unexpected: fall back to the plain submit so the
            // learner is never stuck staring at a dead button.
            form.submit();
          })
          .finally(function () {
            button.disabled = false;
            button.textContent = original;
          });
      });
    });
  }

  function markRun(form) {
    var head = form.querySelector(".action-head strong");
    if (head && !head.querySelector(".tick")) {
      var tick = document.createElement("span");
      tick.className = "tick";
      tick.title = "already run";
      tick.textContent = " ✓";
      head.appendChild(tick);
    }
  }

  /* --- Requester chat ---------------------------------------------------- */
  var chatForm = document.getElementById("chat-form");
  var thread = document.getElementById("thread");
  if (chatForm && thread) {
    scrollThread();
    chatForm.addEventListener("submit", function (event) {
      event.preventDefault();
      var input = chatForm.querySelector('input[name="message"]');
      var text = input.value.trim();
      if (!text) return;

      var button = chatForm.querySelector("button");
      button.disabled = true;
      input.value = "";
      addBubble("me", "You", text);
      var waiting = addBubble("them", "…", "typing…", true);

      // Built by hand rather than from FormData: the input is cleared above so
      // the user sees their message land immediately, which would otherwise
      // send an empty `message` field.
      var payload = new URLSearchParams();
      payload.set("attempt_id",
        chatForm.querySelector('input[name="attempt_id"]').value);
      payload.set("message", text);

      fetch(chatForm.action, {
        method: "POST",
        headers: { "X-Requested-With": "fetch" },
        body: payload,
      })
        .then(function (response) { return response.json(); })
        .then(function (data) {
          waiting.remove();
          if (data.error) {
            addBubble("them", "System", data.error);
          } else {
            addBubble("them", requesterName(), data.reply);
          }
        })
        .catch(function () {
          waiting.remove();
          addBubble("them", "System",
            "That message could not be delivered. Reload and try again.");
        })
        .finally(function () {
          button.disabled = false;
          input.focus();
        });
    });
  }

  function requesterName() {
    var first = thread.querySelector(".bubble.them .from");
    return first ? first.textContent : "Requester";
  }

  function addBubble(side, who, text, pending) {
    var wrap = document.createElement("div");
    wrap.className = "bubble " + side + (pending ? " pending" : "");
    var from = document.createElement("span");
    from.className = "from";
    from.textContent = who;
    var body = document.createElement("p");
    body.textContent = text;
    wrap.appendChild(from);
    wrap.appendChild(body);
    thread.appendChild(wrap);
    scrollThread();
    return wrap;
  }

  function scrollThread() {
    thread.scrollTop = thread.scrollHeight;
  }

  function escapeHtml(value) {
    var div = document.createElement("div");
    div.textContent = value;
    return div.innerHTML;
  }

  /* --- Guard rails on destructive actions -------------------------------- */
  document.querySelectorAll("form.action.danger").forEach(function (form) {
    form.addEventListener(
      "submit",
      function (event) {
        var label = form.querySelector(".action-head strong");
        var name = label ? label.textContent.replace("✓", "").trim() : "this change";
        if (!window.confirm(
              "“" + name + "” changes the tenant and is recorded in your audit " +
              "trail.\n\nHave you gathered enough evidence to justify it?")) {
          event.preventDefault();
          event.stopImmediatePropagation();
        }
      },
      true // capture, so the confirm runs before the fetch handler above
    );
  });
})();
