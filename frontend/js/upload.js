// --- BLOG UPLOAD (DOCX -> ARTICLE) ---
document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("uploadForm");
  if (!form) return;

  const fileInput = document.getElementById("blogFile");
  const dropZone = document.getElementById("dropZone");
  const fileName = document.getElementById("fileName");
  const status = document.getElementById("uploadStatus");
  const submitBtn = document.getElementById("uploadBtn");
  const MAX_BYTES = 8 * 1024 * 1024;

  function formatBytes(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function showStatus(message, kind) {
    status.textContent = message;
    status.className =
      "text-xs font-semibold text-center py-3 px-4 rounded-xl " +
      (kind === "success"
        ? "bg-emerald-500/10 text-emerald-400 border border-emerald-500/20"
        : "bg-rose-500/10 text-rose-400 border border-rose-500/20");
    status.classList.remove("hidden");
  }

  function clearStatus() {
    status.textContent = "";
    status.classList.add("hidden");
  }

  function setSelectedFile(file) {
    if (!file) {
      fileName.textContent = "No file selected";
      return;
    }
    fileName.textContent = `${file.name} · ${formatBytes(file.size)}`;
  }

  function detailMessage(payload, fallback) {
    if (payload && typeof payload.detail === "string") return payload.detail;
    if (payload && Array.isArray(payload.detail)) {
      return payload.detail.map((item) => item.msg || "Invalid input").join(" ");
    }
    return fallback;
  }

  fileInput.addEventListener("change", () => {
    setSelectedFile(fileInput.files[0]);
    clearStatus();
  });

  ["dragenter", "dragover"].forEach((eventName) => {
    dropZone.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropZone.classList.add("is-dragover");
    });
  });

  ["dragleave", "drop"].forEach((eventName) => {
    dropZone.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropZone.classList.remove("is-dragover");
    });
  });

  dropZone.addEventListener("drop", (event) => {
    const files = event.dataTransfer && event.dataTransfer.files;
    if (!files || files.length === 0) return;

    const file = files[0];
    const transfer = new DataTransfer();
    transfer.items.add(file);
    fileInput.files = transfer.files;
    setSelectedFile(file);
    clearStatus();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearStatus();

    const file = fileInput.files[0];
    if (!file) {
      showStatus("Choose a .docx file first.", "error");
      return;
    }
    if (!file.name.toLowerCase().endsWith(".docx")) {
      showStatus("Only Word .docx files are supported.", "error");
      return;
    }
    if (file.size > MAX_BYTES) {
      showStatus("The document is larger than 8 MB.", "error");
      return;
    }

    const titleField = document.getElementById("blogTitle");
    const title = titleField.value.trim();
    if (!title) {
      showStatus("Add a post title.", "error");
      titleField.focus();
      return;
    }

    const formData = new FormData();
    formData.append("file", file);
    formData.append("title", title);
    formData.append("category", document.getElementById("blogCategory").value);
    formData.append("author", document.getElementById("blogAuthor").value.trim());
    formData.append("excerpt", document.getElementById("blogExcerpt").value.trim());
    formData.append("password", document.getElementById("blogPassword").value);

    const originalLabel = submitBtn.textContent;
    submitBtn.disabled = true;
    submitBtn.textContent = "Publishing…";

    try {
      const response = await fetch("/api/blogs/upload", {
        method: "POST",
        body: formData
      });

      let payload = null;
      try {
        payload = await response.json();
      } catch (error) {
        // The server may return a non-JSON error page.
      }

      if (!response.ok) {
        throw new Error(
          detailMessage(payload, `Upload failed with status ${response.status}.`)
        );
      }

      showStatus(`Published “${payload.title}”.`, "success");

      const viewLink = document.createElement("a");
      viewLink.href = payload.url;
      viewLink.target = "_blank";
      viewLink.rel = "noopener noreferrer";
      viewLink.textContent = "View post";
      viewLink.className = "underline font-bold ml-2";
      status.append(viewLink);

      const blogLink = document.createElement("a");
      blogLink.href = "/blogs";
      blogLink.textContent = "See it on the blog page";
      blogLink.className = "underline font-bold ml-2";
      status.append(blogLink);

      status.scrollIntoView({ behavior: "smooth", block: "center" });

      form.reset();
      document.getElementById("blogAuthor").value = "PixelRoot Insights";
      setSelectedFile(null);
    } catch (error) {
      console.error("Blog upload failed:", error);
      showStatus(error.message || "Upload failed. Please try again.", "error");
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = originalLabel;
    }
  });
});
