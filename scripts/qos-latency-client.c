/* Fixed-size TCP echo transactions. CLOCK_MONOTONIC, bounded full transaction,
 * no external runtime dependencies; compile statically for the existing UE. */
#define _POSIX_C_SOURCE 200809L
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#include <math.h>

static double stamp(clockid_t clock) {
    struct timespec ts;
    if (clock_gettime(clock, &ts)) exit(2);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}
static int wait_for(int fd, short events, double deadline) {
    for (;;) {
        double left = deadline - stamp(CLOCK_MONOTONIC);
        if (left <= 0) return 0;
        struct pollfd p = {.fd=fd, .events=events};
        int result = poll(&p, 1, (int)ceil(left*1000));
        if (result < 0 && errno == EINTR) continue;
        return result > 0;
    }
}
int main(int argc, char **argv) {
    if (argc != 5) return 2;
    struct sockaddr_in local = {.sin_family=AF_INET}, peer = {.sin_family=AF_INET};
    int port = atoi(argv[3]); double duration = atof(argv[4]);
    if (inet_pton(AF_INET, argv[1], &local.sin_addr)!=1 ||
        inet_pton(AF_INET, argv[2], &peer.sin_addr)!=1 || port<1 || port>65535 || duration<=0 || duration>20) return 2;
    peer.sin_port=htons(port);
    printf("{\"requestBytes\":64,\"responseBytes\":64,\"maxRateHz\":20,\"deadlineMs\":1000,\"sourceIp\":\"%s\",\"host\":\"%s\",\"port\":%d,\"rows\":[",argv[1],argv[2],port);
    double begin=stamp(CLOCK_MONOTONIC); int seq=0;
    while (stamp(CLOCK_MONOTONIC)-begin < duration) {
        double start=stamp(CLOCK_MONOTONIC), wall=stamp(CLOCK_REALTIME), deadline=start+1;
        char payload[65], received[64]; memset(payload,'x',64); payload[64]=0;
        char prefix[16]; snprintf(prefix,sizeof(prefix),"%08u",(unsigned)seq); memcpy(payload,prefix,8);
        const char *error=""; size_t sent=0, count=0; int fd=socket(AF_INET,SOCK_STREAM,0), ok=0;
        if (fd<0) {error="socket_error";goto done;}
        int flag=1;
        if (fcntl(fd,F_SETFL,O_NONBLOCK)<0 || setsockopt(fd,IPPROTO_TCP,TCP_NODELAY,&flag,sizeof(flag))<0 ||
            bind(fd,(struct sockaddr*)&local,sizeof(local))<0) {error="socket_setup_error";goto done;}
        if (connect(fd,(struct sockaddr*)&peer,sizeof(peer))<0) {
            if (errno!=EINPROGRESS) {error="connect_error";goto done;}
            if (!wait_for(fd,POLLOUT,deadline)) {error="connect_timeout";goto done;}
            socklen_t len=sizeof(flag);
            if (getsockopt(fd,SOL_SOCKET,SO_ERROR,&flag,&len)<0 || flag) {error="connect_error";goto done;}
        }
        while (sent<64) {
            if (!wait_for(fd,POLLOUT,deadline)) {error="write_timeout";goto done;}
            ssize_t n=send(fd,payload+sent,64-sent,MSG_NOSIGNAL);
            if (n<0 && (errno==EAGAIN || errno==EINTR)) continue;
            if (n<=0) {error="write_error";goto done;} sent+=(size_t)n;
        }
        while (count<64) {
            if (!wait_for(fd,POLLIN,deadline)) {error="read_timeout";goto done;}
            ssize_t n=recv(fd,received+count,64-count,0);
            if (n<0 && (errno==EAGAIN || errno==EINTR)) continue;
            if (n<=0) {error="read_error";goto done;} count+=(size_t)n;
        }
        if (memcmp(payload,received,64)) {error="payload_mismatch";goto done;}
        ok=1;
done:;
        double elapsed=stamp(CLOCK_MONOTONIC)-start;
        if (fd>=0) close(fd);
        printf("%s{\"seq\":%d,\"wallStart\":%.9f,\"startOffsetSeconds\":%.9f,\"elapsedMs\":%.6f,\"ok\":%d,\"receivedBytes\":%zu,\"error\":\"%s\"}",
            seq?",":"",seq,wall,start-begin,elapsed*1000,ok,count,error);
        ++seq;
        double pause=0.05-(stamp(CLOCK_MONOTONIC)-start);
        if (pause>0) {struct timespec ts={.tv_sec=0,.tv_nsec=(long)(pause*1e9)}; while(nanosleep(&ts,&ts)<0 && errno==EINTR) {}}
    }
    printf("],\"durationSeconds\":%.9f}\n",stamp(CLOCK_MONOTONIC)-begin);
    return 0;
}
