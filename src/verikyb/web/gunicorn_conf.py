"""The UI's production web server: `gunicorn --config python:verikyb.web.gunicorn_conf`.

gunicorn runs on Linux and macOS only: in the container, and on a server with `make web-prod`, which
listens on 127.0.0.1:5000 instead. `make web` is for development.
"""

wsgi_app = "verikyb.web.app:create_app()"
bind = "0.0.0.0:8000"  # the port the image and the deployment's probes use, as for the API
# A page that follows a run or a chat answer keeps its request open for minutes, and the request
# keeps its thread: many threads, so nobody waits for them. One process, as each loads the UI again.
worker_class = "gthread"
workers = 1
threads = 32
timeout = 120  # seconds without a sign of life before a restart; starting takes a while on a small container
forwarded_allow_ips = "*"  # only the platform's proxy reaches it, and says whether the browser used HTTPS
accesslog = "-"  # to the container's log
control_socket_disable = True  # nothing uses gunicorn's admin interface
