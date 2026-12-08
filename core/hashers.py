from django.contrib.auth.hashers import Argon2PasswordHasher


class TheWeArgon2PasswordHasher(Argon2PasswordHasher):
    """로그인 지연을 줄이기 위한 Argon2id 해시.

    Django 기본 PBKDF2(120만 회)는 소형 EC2에서 로그인 한 번에 1초 이상 걸린다.
    Argon2id는 메모리 사용으로 보안 강도를 확보하므로 CPU 시간이 짧다.
    Django 기본 Argon2 설정은 해시 한 번에 메모리 100MB를 써서 작은 서버에서
    동시 로그인 시 부담이 크므로 OWASP 권장 최소값(19MiB, 2회, 병렬 1)을 쓴다.
    """

    time_cost = 2
    memory_cost = 19 * 1024
    parallelism = 1
