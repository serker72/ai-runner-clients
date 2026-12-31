/*
 * Встраиваемый виджет чата ai-runner.
 *
 * Подключение на сайте заказчика:
 *   <script src="https://<widget-host>/widget.js" defer></script>
 *
 * Всё UI живёт в Shadow DOM (стили сайта не протекают внутрь и наоборот),
 * session_id хранится в localStorage, транспорт — WebSocket с авто-переподключением.
 */
(function () {
  "use strict";

  var script = document.currentScript;
  var baseUrl = (script && script.src ? new URL(script.src) : new URL(window.location.href)).origin;
  var wsUrl = baseUrl.replace(/^http/, "ws") + "/ws/chat";
  /* Ключ сессии неймспейснут по service_code: несколько виджетов на одном сайте
   * не затирают сессии друг друга. LEGACY_* — перенос со старого общего ключа. */
  var STORAGE_PREFIX = "ai_runner_widget_session:";
  var LEGACY_STORAGE_KEY = "ai_runner_widget_session_id";
  var DEFAULT_STORAGE_KEY = STORAGE_PREFIX + "default";

  var config = null;
  var storageKey = DEFAULT_STORAGE_KEY;
  var sessionCache = null;
  var socket = null;
  var reconnectTimer = null;
  var reconnectDelay = 1000;
  var opened = false;
  var unloading = false;
  var resetting = false;
  var welcomeShown = false;

  var host = document.createElement("div");
  host.setAttribute("data-ai-runner-widget", "");
  var shadow = host.attachShadow({ mode: "open" });

  shadow.innerHTML = [
    "<style>",
    ":host { all: initial; }",
    "* { box-sizing: border-box; font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif; }",
    ".launcher {",
    "  position: fixed; right: 20px; bottom: 20px; width: 56px; height: 56px; border-radius: 50%;",
    "  border: none; cursor: pointer; color: #fff; font-size: 24px; line-height: 1;",
    "  background: var(--accent, #2563eb); box-shadow: 0 6px 20px rgba(0, 0, 0, .25); z-index: 2147483000;",
    "}",
    ".panel {",
    "  position: fixed; right: 20px; bottom: 88px; width: 360px; max-width: calc(100vw - 32px);",
    "  height: 520px; max-height: calc(100vh - 120px); display: flex; flex-direction: column;",
    "  background: #fff; border-radius: 16px; overflow: hidden; z-index: 2147483000;",
    "  box-shadow: 0 12px 40px rgba(0, 0, 0, .28);",
    "}",
    ".panel[hidden] { display: none; }",
    ".header {",
    "  display: flex; align-items: center; justify-content: space-between; gap: 8px;",
    "  padding: 14px 16px; background: var(--accent, #2563eb); color: #fff; font-size: 15px; font-weight: 600;",
    "}",
    ".header .actions { display: flex; align-items: center; gap: 4px; }",
    ".header button { background: transparent; border: none; color: inherit; font-size: 22px; cursor: pointer; }",
    ".header button.reset { font-size: 18px; }",
    ".messages { flex: 1; overflow-y: auto; padding: 14px; background: #f6f7f9; display: flex; flex-direction: column; gap: 8px; }",
    ".bubble { max-width: 84%; padding: 9px 12px; border-radius: 14px; font-size: 14px; line-height: 1.4; white-space: pre-wrap; word-wrap: break-word; }",
    ".bubble.user { align-self: flex-end; background: var(--accent, #2563eb); color: #fff; border-bottom-right-radius: 4px; }",
    ".bubble.assistant { align-self: flex-start; background: #fff; color: #111827; border: 1px solid #e5e7eb; border-bottom-left-radius: 4px; }",
    ".bubble.operator { align-self: flex-start; background: #ecfdf5; color: #065f46; border: 1px solid #a7f3d0; border-bottom-left-radius: 4px; }",
    ".bubble.system { align-self: center; background: #fef3c7; color: #92400e; font-size: 13px; text-align: center; }",
    ".role { font-size: 11px; font-weight: 600; text-transform: uppercase; opacity: .7; margin-bottom: 2px; }",
    ".status { padding: 0 14px; font-size: 12px; color: #6b7280; min-height: 16px; }",
    ".esc-bar {",
    "  display: flex; align-items: center; gap: 8px; margin: 0 12px 8px; padding: 8px 10px;",
    "  background: #fef3c7; color: #92400e; border-radius: 10px; font-size: 12px;",
    "}",
    ".esc-bar[hidden] { display: none; }",
    ".esc-bar .esc-text { flex: 1; }",
    ".esc-bar button {",
    "  border: none; border-radius: 8px; padding: 5px 8px; cursor: pointer;",
    "  background: #92400e; color: #fff; font-size: 12px; font-weight: 600;",
    "}",
    ".esc-bar button[hidden] { display: none; }",
    ".composer { display: flex; gap: 8px; padding: 10px 12px 14px; background: #fff; }",
    ".composer textarea {",
    "  flex: 1; resize: none; max-height: 96px; padding: 9px 11px; font-size: 14px; color: #111827;",
    "  border: 1px solid #d1d5db; border-radius: 10px; outline: none;",
    "}",
    ".composer textarea:disabled { background: #f3f4f6; }",
    ".composer .scenario-input {",
    "  flex: 1; padding: 9px 11px; font-size: 14px; color: #111827;",
    "  border: 1px solid #d1d5db; border-radius: 10px; outline: none;",
    "}",
    ".composer button {",
    "  border: none; border-radius: 10px; padding: 0 16px; cursor: pointer; color: #fff;",
    "  background: var(--accent, #2563eb); font-size: 14px; font-weight: 600;",
    "}",
    ".composer button:disabled { opacity: .5; cursor: not-allowed; }",
    ".header button.menu-btn {",
    "  font-size: 12px; font-weight: 600; padding: 4px 8px; border: 1px solid rgba(255, 255, 255, .55);",
    "  border-radius: 8px; background: transparent; color: inherit;",
    "}",
    ".scenario-menu { padding: 0 14px 8px; display: flex; flex-wrap: wrap; gap: 8px; }",
    ".scenario-menu[hidden] { display: none; }",
    ".scenario-menu.layout-chips { flex-direction: row; flex-wrap: wrap; }",
    ".scenario-menu.layout-buttons { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }",
    ".scenario-menu.layout-list { flex-direction: column; }",
    ".scenario-btn {",
    "  border: 1px solid var(--accent, #2563eb); background: #fff; color: var(--accent, #2563eb);",
    "  border-radius: 16px; padding: 7px 12px; font-size: 13px; cursor: pointer;",
    "  text-align: center; text-decoration: none; font-family: inherit;",
    "}",
    ".scenario-menu.layout-buttons .scenario-btn { border-radius: 10px; padding: 10px; width: 100%; }",
    ".scenario-menu.layout-list .scenario-btn { border-radius: 10px; text-align: left; padding: 10px 12px; }",
    ".scenario-btn:disabled { opacity: .5; cursor: not-allowed; }",
    ".input-actions { padding: 0 12px 8px; }",
    ".input-actions[hidden] { display: none; }",
    ".input-cancel {",
    "  border: none; border-radius: 8px; padding: 6px 10px; cursor: pointer;",
    "  background: #f3f4f6; color: #374151; font-size: 12px; font-weight: 600;",
    "}",
    "</style>",
    '<button class="launcher" type="button" aria-label="Открыть чат">💬</button>',
    '<section class="panel" hidden>',
    '  <div class="header"><span class="title">Онлайн-консультант</span>',
    '    <span class="actions">',
    '      <button class="menu-btn" type="button" hidden>Меню</button>',
    '      <button class="reset" type="button" aria-label="Начать новый диалог" title="Начать новый диалог">↺</button>',
    '      <button class="close" type="button" aria-label="Закрыть чат">×</button></span></div>',
    '  <div class="messages" role="log" aria-live="polite"></div>',
    '  <div class="scenario-menu" hidden></div>',
    '  <div class="esc-bar" hidden>',
    '    <span class="esc-text">Подключаю оператора…</span>',
    '    <button class="esc-cancel" type="button">Отменить и вернуться к ассистенту</button>',
    "  </div>",
    '  <div class="input-actions" hidden>',
    '    <button class="input-cancel" type="button">Отмена</button>',
    "  </div>",
    '  <div class="status"></div>',
    '  <form class="composer">',
    '    <textarea rows="1" placeholder="Введите сообщение…" aria-label="Сообщение"></textarea>',
    '    <input class="scenario-input" type="text" placeholder="Введите значение…" aria-label="Значение" hidden>',
    '    <button type="submit">Отправить</button>',
    "  </form>",
    "</section>",
  ].join("\n");

  var launcher = shadow.querySelector(".launcher");
  var panel = shadow.querySelector(".panel");
  var titleEl = shadow.querySelector(".title");
  var messagesEl = shadow.querySelector(".messages");
  var statusEl = shadow.querySelector(".status");
  var escalationBar = shadow.querySelector(".esc-bar");
  var cancelEscalationButton = shadow.querySelector(".esc-cancel");
  var form = shadow.querySelector(".composer");
  var escalated = false;
  var input = form.querySelector("textarea");
  var submitButton = form.querySelector("button");
  var closeButton = shadow.querySelector(".close");
  var resetButton = shadow.querySelector(".reset");
  var menuButton = shadow.querySelector(".menu-btn");
  var scenarioMenuEl = shadow.querySelector(".scenario-menu");
  var scenarioInput = shadow.querySelector(".scenario-input");
  var inputActions = shadow.querySelector(".input-actions");
  var inputCancelButton = shadow.querySelector(".input-cancel");
  var scenarioInputStep = null;
  var scenarioHas = false;

  function storageRead(key) {
    try {
      return window.localStorage.getItem(key);
    } catch (error) {
      return null;
    }
  }

  function storageWrite(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (error) {
      /* приватный режим: живём с сессией в памяти вкладки */
    }
  }

  function storageRemove(key) {
    try {
      window.localStorage.removeItem(key);
    } catch (error) {
      /* игнорируем: сессия остаётся в памяти вкладки */
    }
  }

  function newSessionId() {
    return "web:" + (window.crypto && window.crypto.randomUUID
      ? window.crypto.randomUUID()
      : String(Date.now()) + "-" + Math.random().toString(16).slice(2));
  }

  /**
   * Возвращает session_id вкладки, создавая новый только когда его действительно нет.
   *
   * Порядок: кэш вкладки -> хранилище по ключу service_code -> LEGACY-ключ
   * (однократный перенос) -> новый UUID. Новый UUID не генерируется ни при
   * переподключении, ни при ошибке сети: иначе история диалога терялась бы.
   */
  function sessionId() {
    if (sessionCache) {
      return sessionCache;
    }
    var stored = storageRead(storageKey);
    if (!stored && storageKey !== LEGACY_STORAGE_KEY) {
      stored = storageRead(LEGACY_STORAGE_KEY);
      if (stored) {
        storageWrite(storageKey, stored);
        storageRemove(LEGACY_STORAGE_KEY);
      }
    }
    if (!stored) {
      stored = newSessionId();
      storageWrite(storageKey, stored);
    }
    sessionCache = stored;
    return sessionCache;
  }

  /** Явный сброс сессии («Начать новый диалог»): новый UUID и переподключение. */
  function resetSession() {
    storageRemove(storageKey);
    if (storageKey !== LEGACY_STORAGE_KEY) {
      storageRemove(LEGACY_STORAGE_KEY);
    }
    sessionCache = null;
    sessionId();
    messagesEl.replaceChildren();
    welcomeShown = false;
    scenarioHas = false;
    clearScenarioMenu();
    setScenarioInput(null);
    updateMenuButton();
    setEscalated(false);
    if (config) {
      showWelcome();
    }
    setStatus("");
    if (socket) {
      /* Закрытый по нашей инициативе сокет не должен рвать новое соединение. */
      resetting = true;
      var stale = socket;
      socket = null;
      stale.close();
    }
    connect();
  }

  /** Ключ хранилища по service_code из конфига (до загрузки конфига — общий). */
  function applyStorageKey(serviceCode) {
    var next = STORAGE_PREFIX + (serviceCode || "default");
    if (next === storageKey) {
      return;
    }
    storageKey = next;
    sessionCache = null;
  }

  function setStatus(text) {
    statusEl.textContent = text || "";
  }

  function setEscalated(value) {
    escalated = Boolean(value);
    escalationBar.hidden = !escalated;
    cancelEscalationButton.hidden = !(escalated && config && config.allow_user_cancel_escalation);
    updateMenuButton();
  }

  function updateMenuButton() {
    menuButton.hidden = !(scenarioHas && !escalated);
  }

  function clearScenarioMenu() {
    scenarioMenuEl.replaceChildren();
    scenarioMenuEl.hidden = true;
    scenarioMenuEl.className = "scenario-menu";
  }

  function disableScenarioMenu() {
    Array.prototype.forEach.call(scenarioMenuEl.querySelectorAll("button, a"), function (element) {
      if (element.tagName === "BUTTON") {
        element.disabled = true;
      } else {
        element.style.pointerEvents = "none";
      }
    });
  }

  function setScenarioInput(step) {
    scenarioInputStep = step || null;
    if (!scenarioInputStep) {
      scenarioInput.hidden = true;
      scenarioInput.type = "text";
      input.hidden = false;
      inputActions.hidden = true;
      return;
    }
    var typeMap = { phone: "tel", email: "email", date: "date", number: "number", text: "text" };
    scenarioInput.type = typeMap[scenarioInputStep.input_type] || "text";
    scenarioInput.value = "";
    scenarioInput.hidden = false;
    input.hidden = true;
    inputActions.hidden = !scenarioInputStep.can_cancel;
  }

  function renderScenarioMenu(menu) {
    clearScenarioMenu();
    if (!menu || !menu.buttons || !menu.buttons.length) {
      return;
    }
    var layout = menu.layout === "buttons" || menu.layout === "list" ? menu.layout : "chips";
    scenarioMenuEl.className = "scenario-menu layout-" + layout;
    scenarioMenuEl.hidden = false;
    menu.buttons.forEach(function (button) {
      if (
        button.kind === "open_url" &&
        typeof button.url === "string" &&
        /^https?:\/\//i.test(button.url)
      ) {
        var link = document.createElement("a");
        link.className = "scenario-btn";
        link.href = button.url;
        link.target = button.target === "_self" ? "_self" : "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = button.text || "";
        scenarioMenuEl.appendChild(link);
        return;
      }
      var element = document.createElement("button");
      element.type = "button";
      element.className = "scenario-btn";
      element.textContent = button.text || "";
      element.addEventListener("click", function () {
        if (!socket || socket.readyState !== WebSocket.OPEN) {
          setStatus("Нет соединения, подождите…");
          return;
        }
        disableScenarioMenu();
        addBubble("user", button.text || "");
        socket.send(
          JSON.stringify({ type: "scenario_button", button_id: button.id, step_seq: menu.step_seq })
        );
      });
      scenarioMenuEl.appendChild(element);
    });
  }

  function scrollToBottom() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function addBubble(role, text, options) {
    if (!text) {
      return null;
    }
    var wrapper = document.createElement("div");
    wrapper.className = "bubble " + (role || "assistant");
    if (options && options.label) {
      var label = document.createElement("div");
      label.className = "role";
      label.textContent = options.label;
      wrapper.appendChild(label);
    }
    var body = document.createElement("div");
    body.textContent = text;
    wrapper.appendChild(body);
    messagesEl.appendChild(wrapper);
    scrollToBottom();
    return wrapper;
  }

  function renderMessage(frame) {
    var role = frame.role === "operator" ? "operator" : frame.role;
    addBubble(role, frame.content, { label: role === "operator" ? "Оператор" : "" });
  }

  function handleFrame(frame) {
    if (!frame || typeof frame !== "object") {
      return;
    }
    if (frame.type === "history") {
      messagesEl.replaceChildren();
      (frame.messages || []).forEach(renderMessage);
      if (!frame.messages || !frame.messages.length) {
        showWelcome();
      }
      setEscalated(Boolean(frame.is_escalated));
      if (frame.is_escalated) {
        setStatus("Диалог ведёт оператор");
      }
      scrollToBottom();
      return;
    }
    if (frame.type === "message") {
      renderMessage(frame);
      return;
    }
    if (frame.type === "escalation_state") {
      var nextEscalated = Boolean(frame.is_escalated);
      if (nextEscalated) {
        clearScenarioMenu();
        setScenarioInput(null);
      }
      setEscalated(nextEscalated);
      return;
    }
    if (frame.type === "notice") {
      addBubble("system", frame.content, {});
      return;
    }
    if (frame.type === "scenario") {
      scenarioHas = Boolean(frame.has_scenario);
      updateMenuButton();
      (frame.messages || []).forEach(function (item) {
        addBubble("assistant", item.text, {});
      });
      if (frame.mode === "scenario") {
        renderScenarioMenu(frame.menu);
        setScenarioInput(frame.input);
      } else {
        clearScenarioMenu();
        setScenarioInput(null);
      }
      scrollToBottom();
    }
  }

  function showWelcome() {
    if (welcomeShown || !config) {
      return;
    }
    welcomeShown = true;
    addBubble("assistant", config.welcome_message, {});
  }

  function setComposerEnabled(enabled) {
    input.disabled = !enabled;
    scenarioInput.disabled = !enabled;
    submitButton.disabled = !enabled;
  }

  function applyConfig(data) {
    config = data;
    applyStorageKey(data.service_code);
    titleEl.textContent = data.widget_title || "Онлайн-консультант";
    shadow.host.style.setProperty("--accent", data.accent_color || "#2563eb");
    document.title = document.title || data.widget_title || "";
    setComposerEnabled(Boolean(data.is_active));
    setEscalated(escalated);
    if (!data.is_active) {
      addBubble("system", data.maintenance_message, {});
      setStatus("Чат временно недоступен");
    }
  }

  function loadConfig() {
    return fetch(baseUrl + "/widget/config", { headers: { Accept: "application/json" } })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("widget config request failed: " + response.status);
        }
        return response.json();
      })
      .then(applyConfig)
      .catch(function () {
        setStatus("Не удалось загрузить настройки чата");
      });
  }

  function scheduleReconnect() {
    if (unloading || reconnectTimer !== null) {
      return;
    }
    setStatus("Переподключение…");
    reconnectTimer = window.setTimeout(function () {
      reconnectTimer = null;
      connect();
    }, reconnectDelay);
    reconnectDelay = Math.min(reconnectDelay * 2, 15000);
  }

  function connect() {
    if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
      return;
    }
    var url = wsUrl + "?session_id=" + encodeURIComponent(sessionId());
    url += "&page_url=" + encodeURIComponent(window.location.href);
    socket = new WebSocket(url);

    socket.addEventListener("open", function () {
      reconnectDelay = 1000;
      setStatus("");
      setComposerEnabled(Boolean(!config || config.is_active));
    });
    socket.addEventListener("message", function (event) {
      try {
        handleFrame(JSON.parse(event.data));
      } catch (error) {
        /* игнорируем нечитаемые кадры */
      }
    });
    socket.addEventListener("close", function () {
      if (resetting) {
        resetting = false;
        return;
      }
      socket = null;
      if (unloading) {
        return;
      }
      setComposerEnabled(false);
      scheduleReconnect();
    });
    socket.addEventListener("error", function () {
      setStatus("Соединение потеряно");
    });
  }

  function openPanel() {
    if (opened) {
      return;
    }
    opened = true;
    panel.hidden = false;
    launcher.hidden = true;
    if (config) {
      showWelcome();
    }
    var ready = config ? Promise.resolve() : loadConfig();
    ready.then(function () {
      connect();
      input.focus();
    });
  }

  function closePanel() {
    opened = false;
    panel.hidden = true;
    launcher.hidden = false;
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var activeField = scenarioInputStep ? scenarioInput : input;
    var text = activeField.value.trim();
    if (!text) {
      return;
    }
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      setStatus("Нет соединения, подождите…");
      return;
    }
    if (scenarioInputStep) {
      addBubble("user", text);
      socket.send(JSON.stringify({ type: "scenario_input", text: text }));
    } else {
      socket.send(JSON.stringify({ type: "message", text: text }));
    }
    activeField.value = "";
    activeField.focus();
  });

  input.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new Event("submit", { cancelable: true }));
    }
  });

  scenarioInput.addEventListener("keydown", function (event) {
    if (event.key === "Enter") {
      event.preventDefault();
      form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new Event("submit", { cancelable: true }));
    }
  });

  launcher.addEventListener("click", openPanel);
  closeButton.addEventListener("click", closePanel);
  resetButton.addEventListener("click", resetSession);

  menuButton.addEventListener("click", function () {
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      setStatus("Нет соединения, подождите…");
      return;
    }
    clearScenarioMenu();
    setScenarioInput(null);
    socket.send(JSON.stringify({ type: "scenario_menu" }));
  });

  inputCancelButton.addEventListener("click", function () {
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      setStatus("Нет соединения, подождите…");
      return;
    }
    socket.send(JSON.stringify({ type: "scenario_cancel" }));
  });

  cancelEscalationButton.addEventListener("click", function () {
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      setStatus("Нет соединения, подождите…");
      return;
    }
    socket.send(JSON.stringify({ type: "cancel_escalation" }));
    setEscalated(false);
    setStatus("");
  });

  window.addEventListener("beforeunload", function () {
    unloading = true;
    if (reconnectTimer !== null) {
      window.clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (socket) {
      socket.close();
      socket = null;
    }
  });

  function mount() {
    if (!host.isConnected) {
      document.body.appendChild(host);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount);
  } else {
    mount();
  }
})();
