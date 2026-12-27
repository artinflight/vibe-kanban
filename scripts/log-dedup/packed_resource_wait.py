"""Bounded preflight waiting only; never retry a conversion or credit progress."""
import time


def wait_for_admission(check, resource_error, *, maximum_seconds, stable_seconds=30,
                       observe=lambda value: None, clock=time.monotonic,
                       sleep=time.sleep):
    if (type(maximum_seconds) is not int or not 1 <= maximum_seconds <= 1800
            or type(stable_seconds) is not int or not 1 <= stable_seconds <= 60
            or stable_seconds >= maximum_seconds):
        raise ValueError('Bounded preflight and stable admission interval required')
    began, healthy_since = clock(), None
    while True:
        now = clock()
        if now - began >= maximum_seconds:
            raise TimeoutError('Preflight resource admission did not clear')
        try:
            check()  # The original resource floors and identity checks apply.
        except resource_error as error:
            healthy_since = None
            observe(dict(waiting=True, observation=error.observation))
        else:
            now = clock()
            if now - began >= maximum_seconds:
                raise TimeoutError('Preflight resource admission did not clear')
            if healthy_since is None:
                healthy_since = now
            if now - healthy_since >= stable_seconds:
                return
            observe(dict(waiting=True, stable_for_seconds=now-healthy_since))
        sleep(min(5, max(0, maximum_seconds-(clock()-began))))
