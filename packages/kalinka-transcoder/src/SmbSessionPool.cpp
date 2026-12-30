#include "SmbSessionPool.h"

#include <smb2/smb2.h>

#include <smb2/libsmb2.h>

#include <algorithm>
#include <stdexcept>

SmbSession::SmbSession(const SmbLocation &location, const SmbCredentials &login)
    : server(location.server), share(location.share), credentials(login),
      context(smb2_init_context(), smb2_destroy_context) {
  if (!context)
    throw std::runtime_error("SMB is unavailable");
  const bool guest = login.username.empty();
  smb2_set_user(get(), guest ? "guest" : login.username.c_str());
  smb2_set_password(get(), login.password.c_str());
  // SMB 3.1.1 signing needs a key a guest does not have.
  if (guest)
    smb2_set_version(get(), SMB2_VERSION_ANY2);
  if (!login.domain.empty())
    smb2_set_domain(get(), login.domain.c_str());
}

bool SmbSession::matches(const SmbLocation &location,
                         const SmbCredentials &login) const {
  return server == location.server && share == location.share &&
         credentials.username == login.username &&
         credentials.domain == login.domain &&
         credentials.password == login.password;
}

bool SmbSession::close(smb2fh &file) {
  closed.reset();
  auto reply = [](smb2_context *, int status, void *, void *self) {
    static_cast<SmbSession *>(self)->closed = status;
  };
  return smb2_close_async(get(), &file, reply, this) == 0;
}

SmbSessionPool::SmbSessionPool(size_t capacity,
                               std::chrono::milliseconds lifetime)
    : capacity(capacity), lifetime(lifetime) {
  idle.reserve(capacity);
  worker = std::jthread([this](std::stop_token stop) { expire(stop); });
}

SmbSessionPool &SmbSessionPool::shared() {
  static SmbSessionPool pool;
  return pool;
}

std::unique_ptr<SmbSession>
SmbSessionPool::take(const SmbLocation &location,
                     const SmbCredentials &credentials) {
  std::lock_guard lock(mutex);
  const auto now = Clock::now();
  auto found = std::ranges::find_if(idle, [&](const Entry &entry) {
    return entry.expires > now && entry.session->matches(location, credentials);
  });
  if (found == idle.end())
    return {};
  auto session = std::move(found->session);
  idle.erase(found);
  return session;
}

void SmbSessionPool::put(std::unique_ptr<SmbSession> session) {
  std::unique_ptr<SmbSession> evicted;
  std::lock_guard lock(mutex);
  if (!capacity)
    return;
  if (idle.size() == capacity) {
    evicted = std::move(idle.back().session);
    idle.pop_back();
  }
  idle.insert(idle.begin(), {Clock::now() + lifetime, std::move(session)});
  if (idle.size() == 1)
    changed.notify_one();
}

void SmbSessionPool::expire(std::stop_token stop) {
  std::unique_lock lock(mutex);
  while (!stop.stop_requested()) {
    if (idle.empty()) {
      changed.wait(lock, stop, [this] { return !idle.empty(); });
      continue;
    }
    const auto deadline = idle.back().expires;
    if (Clock::now() < deadline) {
      changed.wait_until(lock, stop, deadline, [] { return false; });
      continue;
    }
    auto expired = std::move(idle.back().session);
    idle.pop_back();
    lock.unlock();
    expired.reset();
    lock.lock();
  }
}
