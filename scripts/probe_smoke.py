"""Run inside the coordinator image with an isolated loopback gRPC service."""

import subprocess
from concurrent import futures

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

service = "embed.EmbedderService"
server = grpc.server(futures.ThreadPoolExecutor(max_workers=1))
checker = health.HealthServicer()
health_pb2_grpc.add_HealthServicer_to_server(checker, server)
port = server.add_insecure_port("127.0.0.1:0")
server.start()
try:
    for state, expected in (("SERVING", 0), ("NOT_SERVING", 4)):
        checker.set(service, health_pb2.HealthCheckResponse.ServingStatus.Value(state))
        result = subprocess.run(
            ["/usr/local/bin/grpc_health_probe", f"-addr=127.0.0.1:{port}", f"-service={service}"],
            timeout=10,
            check=False,
        )
        if result.returncode != expected:
            raise SystemExit(f"probe returned {result.returncode} for {state}")
finally:
    server.stop(0).wait()
