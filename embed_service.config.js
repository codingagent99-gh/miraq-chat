// PM2 app for the embedding service (embed_service/), used by document routing.
//
// Runs on the SHARED virtualenv, like indictrans2. One worker on purpose: one
// copy of the small ONNX model (~100-200 MB in memory) serves every MiraQ
// backend on this server. Threads share the loaded model. Listens on
// localhost only.
//
//   pm2 start embed_service.config.js && pm2 save
module.exports = {
  apps: [
    {
      name: "embed-service",
      script: "/home/apps/varchaswi/miraq-chat/.venv/bin/gunicorn",
      interpreter: "none",
      args: "embed_server:app --bind 127.0.0.1:5022 --workers 1 --threads 4 --timeout 60",
      cwd: "/home/apps/varchaswi/miraq-chat-shopify-multi/embed_service",
      watch: false,
      autorestart: true,
      max_restarts: 5,
      restart_delay: 10000,
      kill_timeout: 5000,
      max_memory_restart: "600M",
      env: { PYTHONUNBUFFERED: "1", EMBED_THREADS: "2" },
      error_file:
        "/home/apps/varchaswi/miraq-chat-shopify-multi/logs/embed-service-error.log",
      out_file:
        "/home/apps/varchaswi/miraq-chat-shopify-multi/logs/embed-service-out.log",
      log_date_format: "YYYY-MM-DD HH:mm:ss",
    },
  ],
};
