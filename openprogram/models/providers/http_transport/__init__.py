"""HTTP transport shared by the provider adapters: clients, the process's
connections and the loop they live on, timeouts, the request deadline and
rate-limit headers. The proxy routing they share with every other managed
client is ``host.security.http_proxy``.
"""
