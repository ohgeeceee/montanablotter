preload_app = True
worker_class = "gthread"
workers = 4
threads = 4  # 2 vCPU: 4 workers x 4 threads = 16 concurrent. 8 threads (32) oversubscribed the box and let bursts queue past the 90s worker timeout.
max_requests = 1500
max_requests_jitter = 250
worker_tmp_dir = "/dev/shm"
timeout = 90
graceful_timeout = 30
keepalive = 5
backlog = 2048

# Per-request timing in the journal (rt = seconds). Added 2027-01-01 so a
# repeat worker timeout/504 can be traced to the route that stalled.
accesslog = "-"
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" rt=%(T)s'
