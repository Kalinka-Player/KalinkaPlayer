#include "SmbFile.h"
#include "SmbSessionPool.h"

#include <smb2/smb2.h>

#include <smb2/libsmb2.h>

#include <fcntl.h>
#include <poll.h>
#include <sys/eventfd.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <deque>
#include <stdexcept>
#include <string_view>
#include <system_error>
#include <vector>

namespace {
constexpr auto kReplyTimeout = std::chrono::seconds(20);
constexpr auto kIdleReplyTimeout = std::chrono::milliseconds(500);

// libsmb2 maps both expired and deleted sessions to EIO.
constexpr uint32_t kNetworkSessionExpired = 0xC000035C;

bool disconnected(smb2_context *context, int status) {
  switch (-status) {
  case ENETRESET:
  case ECONNRESET:
  case ENOTCONN:
  case EPIPE:
  case ETIMEDOUT:
    return true;
  case EIO: {
    const auto error = static_cast<uint32_t>(smb2_get_nterror(context));
    return error == SMB2_STATUS_USER_SESSION_DELETED ||
           error == kNetworkSessionExpired;
  }
  default:
    return false;
  }
}

/// A failed session can be replaced before handing a file to the reader.
struct Disconnected : std::runtime_error {
  using std::runtime_error::runtime_error;
};
} // namespace

std::optional<SmbLocation> parseSmbUri(const std::string &uri) {
  constexpr std::string_view kScheme = "smb://";
  if (!uri.starts_with(kScheme))
    return std::nullopt;
  const auto serverEnd = uri.find('/', kScheme.size());
  const auto shareEnd = serverEnd == std::string::npos
                            ? std::string::npos
                            : uri.find('/', serverEnd + 1);
  if (shareEnd == std::string::npos)
    return std::nullopt;
  SmbLocation location{uri.substr(kScheme.size(), serverEnd - kScheme.size()),
                       uri.substr(serverEnd + 1, shareEnd - serverEnd - 1),
                       uri.substr(shareEnd + 1)};
  if (location.server.empty() || location.share.empty() ||
      location.path.empty())
    return std::nullopt;
  return location;
}

WakeSignal::WakeSignal() : event(eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK)) {
  if (event < 0)
    throw std::system_error(errno, std::generic_category(), "eventfd");
}

WakeSignal::~WakeSignal() { ::close(event); }

void WakeSignal::raise() { eventfd_write(event, 1); }

void WakeSignal::clear() {
  eventfd_t count;
  eventfd_read(event, &count);
}

void WakeSignal::waitFor(std::chrono::milliseconds timeout) {
  pollfd fd{event, POLLIN, 0};
  ::poll(&fd, 1, int(timeout.count()));
}

struct SmbFile::Connection {
  /// A piece of the file, which one request usually brings whole.
  struct Piece {
    uint64_t offset;
    std::vector<uint8_t> data;
    size_t filled = 0;
    bool waiting = false;
    /// Whether no other request was waiting when its last one was made.
    bool alone = false;
    int status = 0;
  };
  using Pieces = std::deque<std::unique_ptr<Piece>>;

  // libsmb2 writes these until the context is gone, so it goes first.
  Pieces asked, forgotten;
  std::unique_ptr<Piece> brought;
  bool answered = false;
  int status = 0;
  std::optional<std::reference_wrapper<smb2fh>> file;
  smb2_stat_64 stat{};
  WakeSignal &wake;
  const std::function<void()> onWake;
  bool healthy = true;
  std::unique_ptr<SmbSession> session;

  Connection(WakeSignal &wake, std::function<void()> onWake)
      : wake(wake), onWake(std::move(onWake)) {}

  static void reply(smb2_context *, int status, void *, void *self) {
    auto *connection = static_cast<Connection *>(self);
    connection->status = status;
    connection->answered = true;
  }

  static void opened(smb2_context *ctx, int status, void *data, void *self) {
    reply(ctx, status, data, self);
    if (status >= 0 && data)
      static_cast<Connection *>(self)->file = *static_cast<smb2fh *>(data);
  }

  [[noreturn]] void fail(const char *action, const char *detail = "") {
    healthy = false;
    throw std::runtime_error(std::string("SMB ") + action + " failed" + detail);
  }

  static void fill(smb2_context *, int status, void *, void *self) {
    auto *piece = static_cast<Piece *>(self);
    piece->waiting = false;
    piece->status = status;
    if (status > 0)
      piece->filled += size_t(status);
  }

  /// Requests what @p piece still lacks.
  void request(Piece &piece) {
    const auto waits = [](const auto &other) { return other->waiting; };
    piece.alone = std::ranges::none_of(asked, waits) &&
                  std::ranges::none_of(forgotten, waits);
    piece.waiting = true; // The reply may come before the call returns.
    if (smb2_pread_async(session->get(), &file->get(),
                         piece.data.data() + piece.filled,
                         uint32_t(piece.data.size() - piece.filled),
                         piece.offset + piece.filled, fill, &piece) < 0) {
      piece.waiting = false;
      fail("read");
    }
  }

  /// Runs @p begin, which starts one request, and waits for its reply.
  template <typename Begin>
  void call(const char *action, Begin &&begin,
            std::chrono::milliseconds timeout = kReplyTimeout) {
    answered = false;
    const int started = begin();
    if (started >= 0)
      waitUntil([this] { return answered; }, action, timeout);
    const int result = started < 0 ? started : status;
    if (result < 0) {
      if (disconnected(session->get(), result))
        throw Disconnected("SMB connection failed");
      fail(action);
    }
  }

  template <typename Done>
  void waitUntil(Done &&done, const char *action,
                 std::chrono::milliseconds timeout = kReplyTimeout) {
    const auto deadline = std::chrono::steady_clock::now() + timeout;
    healthy = false;
    while (!done())
      serve(done, action, deadline);
    healthy = true;
  }

  template <typename Done>
  void serve(Done &done, const char *action,
             std::chrono::steady_clock::time_point deadline) {
    const auto left = std::chrono::ceil<std::chrono::milliseconds>(
        deadline - std::chrono::steady_clock::now());
    if (left.count() <= 0)
      throw Disconnected(std::string("SMB ") + action +
                         " failed: the server does not answer");
    // Several while it connects: one for each address it tries.
    size_t count = 0;
    int nextAddress = -1;
    const auto *fds = smb2_get_fds(session->get(), &count, &nextAddress);
    std::vector<pollfd> waits{{wake.fd(), POLLIN, 0}};
    for (size_t i = 0; i < count; ++i)
      waits.push_back({fds[i], short(smb2_which_events(session->get())), 0});
    const bool triesNext = nextAddress >= 0 && nextAddress < left.count();
    const int ready = ::poll(waits.data(), waits.size(),
                             triesNext ? nextAddress : int(left.count()));
    if (waits[0].revents) {
      wake.clear();
      onWake();
    }
    if (ready == 0 && triesNext && smb2_service_fd(session->get(), -1, 0) < 0)
      throw Disconnected("SMB connection failed");
    for (size_t i = 1; i < waits.size() && !done(); ++i)
      if (waits[i].revents &&
          smb2_service_fd(session->get(), waits[i].fd, waits[i].revents) < 0)
        throw Disconnected("SMB connection failed");
  }

  bool reusable() const {
    auto complete = [](const auto &piece) {
      return !piece->waiting && piece->status >= 0;
    };
    return healthy && std::ranges::all_of(asked, complete) &&
           std::ranges::all_of(forgotten, complete);
  }

  void open(const SmbLocation &location,
            std::chrono::milliseconds timeout = kReplyTimeout) {
    call(
        "open",
        [&] {
          return smb2_open_async(session->get(), location.path.c_str(),
                                 O_RDONLY, opened, this);
        },
        timeout);
    if (!file)
      fail("open");
    call(
        "open",
        [&] {
          return smb2_fstat_async(session->get(), &file->get(), &stat, reply,
                                  this);
        },
        timeout);
    if (stat.smb2_type != SMB2_TYPE_FILE)
      throw std::runtime_error("SMB open failed: not a file");
  }
};

SmbFile::SmbFile(const SmbLocation &location, const SmbCredentials &credentials,
                 WakeSignal &wake, std::function<void()> onWake)
    : connection(std::make_unique<Connection>(wake, std::move(onWake))) {
  auto &reader = *connection;
  reader.session = SmbSessionPool::shared().take(location, credentials);
  if (reader.session) {
    try {
      reader.waitUntil(
          [&] { return reader.session->closeStatus().has_value(); }, "close",
          kIdleReplyTimeout);
      if (reader.session->closeStatus() == 0) {
        reader.open(location, kIdleReplyTimeout);
        return;
      }
    } catch (const Disconnected &) {
      // A NAS may drop an idle session between tracks.
    }
    reader.session.reset();
    reader.file.reset();
  }
  reader.session = std::make_unique<SmbSession>(location, credentials);
  const auto user =
      credentials.username.empty() ? "guest" : credentials.username.c_str();
  reader.call("connection", [&] {
    return smb2_connect_share_async(
        reader.session->get(), location.server.c_str(), location.share.c_str(),
        user, Connection::reply, &reader);
  });
  reader.open(location);
}

SmbFile::~SmbFile() {
  if (connection->reusable() &&
      connection->session->close(connection->file->get()))
    SmbSessionPool::shared().put(std::move(connection->session));
}

uint64_t SmbFile::size() const { return connection->stat.smb2_size; }

void SmbFile::ask(uint64_t offset, size_t maximum) {
  const auto bytes =
      std::min<uint64_t>(std::min(maximum, kPieceBytes), size() - offset);
  // Kept before libsmb2 is given its address.
  connection->asked.push_back(std::make_unique<Connection::Piece>(
      Connection::Piece{offset, std::vector<uint8_t>(bytes)}));
  connection->request(*connection->asked.back());
}

size_t SmbFile::asked() const {
  size_t bytes = 0;
  for (const auto &piece : connection->asked)
    bytes += piece->data.size();
  return bytes;
}

std::span<const uint8_t> SmbFile::next() {
  auto &asked = connection->asked;
  while (!asked.empty()) {
    auto &piece = *asked.front();
    if (!piece.waiting) {
      if (piece.status < 0)
        connection->fail("read");
      // libsmb2 does not check the length of a reply to an empty request.
      if (piece.filled > piece.data.size())
        connection->fail("read", ": more came than was asked");
      if (piece.filled == piece.data.size()) {
        connection->brought = std::move(asked.front());
        asked.pop_front();
        return connection->brought->data;
      }
      // libsmb2 may send an empty request while others use up what the server
      // allows at once.
      if (piece.status == 0 && piece.alone)
        connection->fail("read", ": the file ended early");
      connection->request(piece);
    }
    connection->waitUntil(
        [&] { return asked.empty() || !asked.front()->waiting; }, "read");
  }
  return {};
}

void SmbFile::forget() {
  auto &forgotten = connection->forgotten;
  std::erase_if(forgotten, [](const auto &piece) { return !piece->waiting; });
  std::ranges::move(connection->asked, std::back_inserter(forgotten));
  connection->asked.clear();
}
