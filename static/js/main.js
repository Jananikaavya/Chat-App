
let socket = io();
let currentChatId = null;
let messagesDiv = null;
let typingTimer = null;
let pendingReadIds = [];

function scrollToBottom() {
  messagesDiv.scrollTop = messagesDiv.scrollHeight;
}

function renderMessage(m) {
  const me = document.body.dataset.me;
  const who = (m.sender_id && parseInt(m.sender_id) == parseInt(me)) ? "me" : "other";
  const wrapper = document.createElement("div");
  wrapper.className = `message ${who}`;
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  if (m.content) {
    bubble.textContent = m.content;
  } else if (m.file_path) {
    const ext = m.file_path.split('.').pop().toLowerCase();
    if (['png','jpg','jpeg','gif','webp'].includes(ext)) {
      const img = document.createElement('img');
      img.src = `/uploads/${m.file_path}`;
      img.style.maxWidth = "220px";
      img.className = "img-thumbnail";
      bubble.appendChild(img);
    } else if (['mp4'].includes(ext)) {
      const video = document.createElement('video');
      video.src = `/uploads/${m.file_path}`;
      video.controls = true;
      video.style.maxWidth = "260px";
      bubble.appendChild(video);
    } else if (['mp3','wav','ogg'].includes(ext)) {
      const audio = document.createElement('audio');
      audio.src = `/uploads/${m.file_path}`;
      audio.controls = true;
      bubble.appendChild(audio);
    } else {
      const a = document.createElement('a');
      a.href = `/uploads/${m.file_path}`;
      a.textContent = `Download ${m.file_path}`;
      a.target = "_blank";
      bubble.appendChild(a);
    }
  }
  const meta = document.createElement("div");
  meta.className = "meta";
  const dt = new Date(m.created_at);
  meta.textContent = `${m.sender} • ${dt.toLocaleString()}`;
  wrapper.appendChild(bubble);
  wrapper.appendChild(meta);
  messagesDiv.appendChild(wrapper);
}

function loadMessages(chatId) {
  fetch(`/api/chats/${chatId}/messages`).then(r => r.json()).then(items => {
    messagesDiv.innerHTML = "";
    items.forEach(renderMessage);
    scrollToBottom();
    // mark read
    const ids = items.map(i => i.id);
    if (ids.length) {
      socket.emit("mark_read", { message_ids: ids, chat_id: chatId });
    }
  });
}

function setActiveChat(li) {
  document.querySelectorAll(".chat-item").forEach(x => x.classList.remove("active"));
  li.classList.add("active");
}

window.addEventListener("DOMContentLoaded", () => {
  messagesDiv = document.querySelector("#messages");
  document.body.dataset.me = "{{ current_user.id if current_user.is_authenticated else 0 }}";

  document.querySelectorAll(".chat-item").forEach(li => {
    li.addEventListener("click", () => {
      currentChatId = parseInt(li.dataset.chatId);
      setActiveChat(li);
      document.querySelector("#chatTitle").textContent = li.querySelector(".fw-semibold").textContent;
      document.querySelector("#uploadChatId").value = currentChatId;
      messagesDiv.innerHTML = "<div class='text-muted text-center'>Loading…</div>";
      socket.emit("join", { chat_id: currentChatId });
      loadMessages(currentChatId);
    });
  });

  const form = document.querySelector("#messageForm");
  const input = document.querySelector("#messageInput");
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    if (!currentChatId) return;
    const text = input.value.trim();
    if (!text) return;
    socket.emit("send_message", { chat_id: currentChatId, content: text });
    input.value = "";
    socket.emit("stop_typing", { chat_id: currentChatId });
  });

  input.addEventListener("input", () => {
    if (!currentChatId) return;
    socket.emit("typing", { chat_id: currentChatId });
    clearTimeout(typingTimer);
    typingTimer = setTimeout(() => socket.emit("stop_typing", { chat_id: currentChatId }), 1000);
  });

  // File upload
  const fileForm = document.querySelector("#fileUploadForm");
  fileForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!currentChatId) return;
    const fd = new FormData(fileForm);
    fd.set("chat_id", currentChatId);
    const btn = document.querySelector("#sendFileBtn");
    btn.disabled = true;
    const res = await fetch("/upload", { method: "POST", body: fd });
    btn.disabled = false;
    if (!res.ok) alert("Upload failed");
  });

  // Socket events
  socket.on("new_message", (m) => {
    if (m.chat_id === currentChatId) {
      renderMessage(m);
      scrollToBottom();
      // Immediately mark as read
      socket.emit("mark_read", { message_ids: [m.id], chat_id: currentChatId });
    } else {
      // TODO: show unread badge on chat list item
    }
  });

  socket.on("typing", (d) => {
    if (d.chat_id === currentChatId) {
      const ti = document.querySelector("#typingIndicator");
      ti.classList.remove("d-none");
      ti.textContent = `${d.user} is typing…`;
    }
  });

  socket.on("stop_typing", (d) => {
    if (d.chat_id === currentChatId) {
      const ti = document.querySelector("#typingIndicator");
      ti.classList.add("d-none");
    }
  });

  socket.on("read_receipts", (d) => {
    // Could add UI ticks
    // console.log("Read by", d.user_id, d.message_ids);
  });

  socket.on("presence", (d) => {
    const dot = document.querySelector(`.presence-dot[data-user-id="${d.user_id}"]`);
    if (dot) {
      dot.textContent = d.online ? "online" : "offline";
      dot.classList.toggle("bg-success", d.online);
      dot.classList.toggle("bg-secondary", !d.online);
    }
  });
});
