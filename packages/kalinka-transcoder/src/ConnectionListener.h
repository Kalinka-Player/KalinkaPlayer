#pragma once

#include <boost/asio.hpp>
#include <boost/beast/core.hpp>
#include <spdlog/spdlog.h>

#include <chrono>
#include <functional>
#include <list>
#include <memory>
#include <stop_token>
#include <system_error>
#include <thread>
#include <utility>

/// One client of a ConnectionListener, on a thread and an io_context of its
/// own.
template <typename Protocol> class ClientConnection {
public:
  using Stream = boost::beast::basic_stream<Protocol>;
  using Cut = std::stop_callback<std::function<void()>>;

  Stream &stream() { return socketStream; }
  boost::asio::io_context &context() { return own; }

  /// Starts an asynchronous operation with @p begin and waits for it, so that
  /// it can time out and be cut off, which a blocking one cannot.
  template <typename Begin> boost::beast::error_code run(Begin &&begin) {
    boost::beast::error_code result;
    begin(
        [&result](boost::beast::error_code error, size_t) { result = error; });
    own.restart();
    own.run();
    return result;
  }

  /// Closes the socket under whatever waits on it once @p stop is requested,
  /// for as long as what this returns is held.
  std::unique_ptr<Cut> cutOff(std::stop_token stop) {
    return std::make_unique<Cut>(stop, [this] {
      boost::asio::post(own, [this] {
        boost::beast::error_code ignored;
        socketStream.socket().close(ignored);
      });
    });
  }

  /**
   * @param serve Runs on the connection's thread until it is done with it.
   * @param done Called on that thread as its last act.
   * @throws std::system_error when no thread can be had.
   */
  void start(std::function<void(ClientConnection &, std::stop_token)> serve,
             std::function<void()> done) {
    thread = std::jthread([this, serve = std::move(serve),
                           done = std::move(done)](std::stop_token stop) {
      try {
        serve(*this, stop);
      } catch (const std::exception &error) {
        spdlog::warn("Connection failed: {}", error.what());
      }
      boost::beast::error_code ignored;
      socketStream.socket().shutdown(Protocol::socket::shutdown_send, ignored);
      socketStream.socket().close(ignored);
      done();
    });
  }

private:
  boost::asio::io_context own;
  Stream socketStream{own};
  std::jthread thread; ///< Last, so it ends before what it uses goes.
};

/**
 * @brief Accepts connections and serves each on a thread of its own, so none
 * waits for or disturbs another.
 * @note Its calls belong to the io_context's thread. It must outlive that
 * io_context's last run.
 */
template <typename Protocol> class ConnectionListener {
public:
  using Connection = ClientConnection<Protocol>;
  using Serve = std::function<void(Connection &, std::stop_token)>;
  using Acceptor = typename Protocol::acceptor;

  /// @param most Connections at once; any more are hung up on.
  ConnectionListener(boost::asio::io_context &ioc, Acceptor listening,
                     size_t most, Serve serve)
      : ioc(ioc), acceptor(std::move(listening)), acceptRetry(ioc), most(most),
        serve(std::move(serve)) {
    accept();
  }
  ~ConnectionListener() { stop(); }

  typename Protocol::endpoint endpoint() const {
    return acceptor.local_endpoint();
  }

  /// Cuts off every connection and stops listening.
  void stop() {
    boost::beast::error_code ignored;
    acceptor.close(ignored);
    acceptRetry.cancel();
    connections.clear();
  }

private:
  static constexpr auto kAcceptRetryDelay = std::chrono::milliseconds(200);

  boost::asio::io_context &ioc;
  Acceptor acceptor;
  boost::asio::steady_timer acceptRetry;
  const size_t most;
  const Serve serve;
  std::list<std::unique_ptr<Connection>> connections;

  void accept() {
    auto incoming = std::make_shared<std::unique_ptr<Connection>>();
    try {
      *incoming = std::make_unique<Connection>();
    } catch (const std::exception &error) {
      spdlog::warn("Cannot take a connection yet: {}", error.what());
      return acceptLater();
    }
    acceptor.async_accept((*incoming)->stream().socket(),
                          [this, incoming](boost::beast::error_code error) {
                            if (!acceptor.is_open())
                              return;
                            // Out of descriptors, most likely: at once, it
                            // would only spin.
                            if (error)
                              return acceptLater();
                            take(std::move(*incoming));
                            accept();
                          });
  }

  /// After a pause, for what is short to be given back.
  void acceptLater() {
    acceptRetry.expires_after(kAcceptRetryDelay);
    acceptRetry.async_wait([this](boost::beast::error_code error) {
      // Cancelling comes too late for a wait that is already over.
      if (!error && acceptor.is_open())
        accept();
    });
  }

  /// Serves @p incoming, or hangs up on it when there is no room or thread.
  void take(std::unique_ptr<Connection> incoming) {
    if (connections.size() >= most)
      return;
    const auto at = connections.insert(connections.end(), std::move(incoming));
    try {
      (*at)->start(serve, [this, at] {
        boost::asio::post(ioc, [this, at] {
          if (acceptor.is_open())
            connections.erase(at);
        });
      });
    } catch (const std::system_error &error) {
      spdlog::warn("Turning a connection away: {}", error.what());
      connections.erase(at);
    }
  }
};
