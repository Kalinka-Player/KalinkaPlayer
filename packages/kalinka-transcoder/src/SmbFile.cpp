#include "SmbFile.h"

#include <smb2/smb2.h>

#include <smb2/libsmb2.h>

#include <fcntl.h>
#include <poll.h>
#include <sys/eventfd.h>
#include <unistd.h>

#include <algorithm>
#include <deque>
#include <stdexcept>
#include <string_view>
#include <system_error>
#include <vector>

namespace {
constexpr auto kReplyTimeout = std::chrono::seconds(20);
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
  using Context =
      std::unique_ptr<smb2_context, decltype(&smb2_destroy_context)>;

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
  smb2fh *file = nullptr;
  smb2_stat_64 stat{};
  WakeSignal &wake;
  const std::function<void()> onWake;
  Context context{smb2_init_context(), smb2_destroy_context};

  Connection(WakeSignal &wake, std::function<void()> onWake)
      : wake(wake), onWake(std::move(onWake)) {
    if (!context)
      throw std::runtime_error("SMB is unavailable");
  }

  static void reply(smb2_context *, int status, void *data, void *self) {
    auto *connection = static_cast<Connection *>(self);
    connection->status = status;
    connection->answered = true;
    if (status >= 0 && !connection->file)
      connection->file = static_cast<smb2fh *>(data);
  }

  [[noreturn]] void fail(const char *action) {
    throw std::runtime_error(std::string("SMB ") + action +
                             " failed: " + smb2_get_error(context.get()));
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
    if (smb2_pread_async(context.get(), file, piece.data.data() + piece.filled,
                         uint32_t(piece.data.size() - piece.filled),
                         piece.offset + piece.filled, fill, &piece) < 0) {
      piece.waiting = false;
      fail("read");
    }
  }

  /// Runs @p begin, which starts one request, and waits for its reply.
  /// @return What the reply came with, never negative.
  template <typename Begin> int call(const char *action, Begin &&begin) {
    answered = false;
    if (begin() < 0)
      fail(action);
    waitUntil([this] { return answered; }, action);
    if (status < 0)
      fail(action);
    return status;
  }

  template <typename Done> void waitUntil(Done &&done, const char *action) {
    const auto deadline = std::chrono::steady_clock::now() + kReplyTimeout;
    while (!done())
      serve(done, action, deadline);
  }

  template <typename Done>
  void serve(Done &done, const char *action,
             std::chrono::steady_clock::time_point deadline) {
    const auto left = std::chrono::ceil<std::chrono::milliseconds>(
        deadline - std::chrono::steady_clock::now());
    if (left.count() <= 0)
      throw std::runtime_error(std::string("SMB ") + action +
                               " failed: the server does not answer");
    // Several while it connects: one for each address it tries.
    size_t count = 0;
    int nextAddress = -1;
    const auto *fds = smb2_get_fds(context.get(), &count, &nextAddress);
    std::vector<pollfd> waits{{wake.fd(), POLLIN, 0}};
    for (size_t i = 0; i < count; ++i)
      waits.push_back({fds[i], short(smb2_which_events(context.get())), 0});
    const bool triesNext = nextAddress >= 0 && nextAddress < left.count();
    const int ready = ::poll(waits.data(), waits.size(),
                             triesNext ? nextAddress : int(left.count()));
    if (waits[0].revents) {
      wake.clear();
      onWake();
    }
    if (ready == 0 && triesNext && smb2_service_fd(context.get(), -1, 0) < 0)
      fail(action);
    for (size_t i = 1; i < waits.size() && !done(); ++i)
      if (waits[i].revents &&
          smb2_service_fd(context.get(), waits[i].fd, waits[i].revents) < 0)
        fail(action);
  }
};

SmbFile::SmbFile(const SmbLocation &location, const SmbCredentials &credentials,
                 WakeSignal &wake, std::function<void()> onWake)
    : connection(std::make_unique<Connection>(wake, std::move(onWake))) {
  auto *context = connection->context.get();
  const bool guest = credentials.username.empty();
  const auto user = guest ? std::string("guest") : credentials.username;
  smb2_set_user(context, user.c_str());
  smb2_set_password(context, credentials.password.c_str());
  // From SMB 3.1.1 on libsmb2 signs even a guest's requests, for which there is
  // no key, and servers refuse them.
  if (guest)
    smb2_set_version(context, SMB2_VERSION_ANY2);
  if (!credentials.domain.empty())
    smb2_set_domain(context, credentials.domain.c_str());
  connection->call("connection", [&] {
    return smb2_connect_share_async(context, location.server.c_str(),
                                    location.share.c_str(), user.c_str(),
                                    Connection::reply, connection.get());
  });
  connection->call("open", [&] {
    return smb2_open_async(context, location.path.c_str(), O_RDONLY,
                           Connection::reply, connection.get());
  });
  connection->call("open", [&] {
    return smb2_fstat_async(context, connection->file, &connection->stat,
                            Connection::reply, connection.get());
  });
  if (connection->stat.smb2_type != SMB2_TYPE_FILE)
    throw std::runtime_error("SMB open failed: not a file");
}

SmbFile::~SmbFile() = default;

uint64_t SmbFile::size() const { return connection->stat.smb2_size; }

void SmbFile::ask(uint64_t offset) {
  const auto bytes = std::min<uint64_t>(kPieceBytes, size() - offset);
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
        throw std::runtime_error("SMB read failed: more came than was asked");
      if (piece.filled == piece.data.size()) {
        connection->brought = std::move(asked.front());
        asked.pop_front();
        return connection->brought->data;
      }
      // libsmb2 may send an empty request while others use up what the server
      // allows at once.
      if (piece.status == 0 && piece.alone)
        throw std::runtime_error("SMB read failed: the file ended early");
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
