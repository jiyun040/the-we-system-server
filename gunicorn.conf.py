# gunicorn은 작업 디렉터리의 이 파일을 자동으로 읽는다.
# 명령줄 옵션(systemd 유닛의 ExecStart)이 이 값보다 우선한다.
import os

# 동기 워커 2개로는 로그인·bootstrap 처리 중 다른 요청이 줄을 섰다.
# 스레드를 쓰면 gthread 워커로 동작해 프로세스 수(메모리)는 적게 유지하면서
# DB·네트워크 대기 중에도 다른 요청을 처리할 수 있다.
worker_class = "gthread"
workers = int(os.getenv("GUNICORN_WORKERS", "3"))
threads = int(os.getenv("GUNICORN_THREADS", "4"))
timeout = int(os.getenv("GUNICORN_TIMEOUT", "60"))
graceful_timeout = 30
