#!/usr/bin/env python3
"""Exercise the actual patched AirPlay RTP sender with injected send outcomes."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile


HARNESS = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

struct airplay_session
{
  int server_fd;
  bool supports_encryption;
  bool rtp_send_buffer_full;
  const char *devname;
  unsigned failures;
};

struct rtp_packet
{
  uint8_t *data;
  size_t data_len;
};

static int socket_error;
static unsigned sends;
static unsigned encrypted_frees;

static int
packet_encrypt(uint8_t **data, size_t *len, struct rtp_packet *pkt, struct airplay_session *session)
{
  assert(session->supports_encryption);
  *len = pkt->data_len;
  *data = malloc(*len);
  assert(*data);
  memcpy(*data, pkt->data, *len);
  return 0;
}

static ssize_t
fake_send(int fd, const uint8_t *data, size_t len, int flags)
{
  assert(fd == 42 && data[0] == 123 && len == 1 && flags == 0);
  sends++;
  if (socket_error)
    {
      errno = socket_error;
      return -1;
    }

  // A stale errno must not turn a successful send into an error.
  errno = ENOBUFS;
  return (ssize_t)len;
}

static void
fake_free(void *data)
{
  encrypted_frees++;
  free(data);
  // Check that the send error was captured before encrypted buffer cleanup.
  errno = EINVAL;
}

static void
deferred_session_failure(struct airplay_session *session)
{
  session->failures++;
}

#define send fake_send
#define free fake_free
#define DPRINTF(...) ((void)0)
"""

TEST = r"""
static void
expect_send(struct airplay_session *session, struct rtp_packet *pkt, int error, unsigned failures)
{
  unsigned previous_sends = sends;
  unsigned previous_frees = encrypted_frees;
  socket_error = error;

  assert(packet_send(session, pkt) == (error ? -1 : 0));
  assert(session->failures == failures);
  assert(sends == previous_sends + 1);
  assert(encrypted_frees == previous_frees + session->supports_encryption);
}

static void
test_sender(bool encrypted)
{
  uint8_t audio[] = {123};
  struct rtp_packet pkt = {.data = audio, .data_len = sizeof(audio)};
  struct airplay_session first = {.server_fd = 42, .supports_encryption = encrypted};
  struct airplay_session second = first;

  // Separate devices keep independent send state.
  expect_send(&first, &pkt, ENOBUFS, 0);
  expect_send(&second, &pkt, ENOBUFS, 0);

  // A successful send makes the next isolated failure eligible again.
  expect_send(&first, &pkt, 0, 0);
  expect_send(&first, &pkt, ENOBUFS, 0);

  // Consecutive buffer failures and other socket errors trigger recovery.
  expect_send(&first, &pkt, ENOBUFS, 1);
  expect_send(&second, &pkt, ECONNREFUSED, 1);

  struct airplay_session fresh = {.server_fd = 42, .supports_encryption = encrypted};
  expect_send(&fresh, &pkt, ECONNREFUSED, 1);
}

int main(void)
{
  test_sender(false);
  test_sender(true);
  return 0;
}
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Patched src/outputs/airplay.c")
    source = parser.parse_args().source.read_text()
    start = source.index("static int\npacket_send(")
    end = source.index("static void\ncontrol_packet_send(", start)

    with tempfile.TemporaryDirectory(prefix="airplay-rtp-enobufs-") as directory:
        c_file = Path(directory) / "test.c"
        executable = Path(directory) / "test"
        c_file.write_text(HARNESS + source[start:end] + TEST)
        subprocess.run(
            [
                os.environ.get("CC", "cc"),
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-Wno-sign-compare",
                str(c_file),
                "-o",
                str(executable),
            ],
            check=True,
        )
        subprocess.run([executable], check=True)

    print("PASS: AirPlay RTP sender keeps sessions after isolated ENOBUFS and fails on persistent or other send errors")


if __name__ == "__main__":
    main()
