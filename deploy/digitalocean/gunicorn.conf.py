"""One process shares dataset caches and locks; threads serve concurrent requests."""
bind = "127.0.0.1:5001"
workers = 1
worker_class = "gthread"
threads = 4
timeout = 180
graceful_timeout = 60
accesslog = "-"
errorlog = "-"
capture_output = True
forwarded_allow_ips = "127.0.0.1,::1"


def post_worker_init(worker):
    from app import preload_site_cache
    preload_site_cache()
