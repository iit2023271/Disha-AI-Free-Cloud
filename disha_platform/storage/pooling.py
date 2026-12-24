"""Small synchronous PG transaction pool, opt-in; no background threads or network at startup.

Size is per Store object *per process*, not per machine. Bounded wait applies
to saturated slot admission, not to SQL execution, reset or establishing TCP.
Never transfer a transaction or a live pool between processes.
"""
import os
import threading
import time


class PoolUnavailable(Exception):
    def __init__(self,code):self.code=code;super().__init__(code)


class BoundedPool:
    def __init__(self,connect,cap,timeout):
        self._connect=connect
        self.capacity=cap
        self.timeout=timeout
        self.pid=os.getpid()
        self._cv=threading.Condition()
        self._idle=[]
        self._count=0
        self._leased=0
        self._waiting=0
        self._denied=0
        self._closed=False

    def check_pid(self):
        # Do not acquire inherited mutexes, query or close inherited sockets.
        # Startup code should construct each process's pool after fork.
        if self.pid!=os.getpid():raise PoolUnavailable('pool_recreate_after_fork')

    def acquire(self):
        self.check_pid()
        deadline=time.monotonic()+self.timeout
        create=False
        with self._cv:
            while True:
                if self._closed:raise PoolUnavailable('database_pool_closed')
                if self._idle:
                    conn=self._idle.pop()
                    if conn.closed:
                        self._count-=1;continue
                    self._leased+=1;break
                if self._count<self.capacity:
                    self._count+=1;self._leased+=1;create=True;break
                remaining=deadline-time.monotonic()
                if remaining<=0 or self._waiting>=self.capacity*2+16:
                    self._denied+=1;raise PoolUnavailable('database_pool_busy')
                self._waiting+=1
                try:self._cv.wait(remaining)
                finally:self._waiting-=1
        if create:
            try:conn=self._connect()
            except BaseException:
                with self._cv:
                    self._count-=1;self._leased-=1;self._cv.notify()
                raise
        return conn

    @staticmethod
    def reset(conn):
        if conn.closed or conn.broken:return False
        # DISCARD ALL must run outside a transaction. Clears temporary objects,
        # advisory locks, LISTEN subscriptions, search path and SET changes.
        # Pooled connections use prepare_threshold=None, so no client prepared
        # statement cache can diverge from the server after DISCARD ALL.
        try:
            conn.rollback()
            conn.autocommit=True
            conn.execute('DISCARD ALL',prepare=False)
            conn.autocommit=False
            return True
        except Exception:return False

    def release(self,conn):
        if self.pid!=os.getpid():return
        ok=self.reset(conn)
        with self._cv:
            self._leased-=1
            dispose=not ok or self._closed
            if dispose:self._count-=1
            else:self._idle.append(conn)
            self._cv.notify()
        if dispose:conn.close()

    def close(self):
        if self.pid!=os.getpid():return
        with self._cv:
            self._closed=True
            idle,self._idle=self._idle,[]
            self._count-=len(idle);self._cv.notify_all()
        for conn in idle:conn.close()

    def stats(self):
        self.check_pid()
        with self._cv:
            return {'capacity':self.capacity,'open':self._count,'idle':len(self._idle),
                    'leased':self._leased,'waiting':self._waiting,'rejected':self._denied,'closed':self._closed}
