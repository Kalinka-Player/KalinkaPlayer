#pragma once

#include "TranscodeStore.h"

#include <boost/asio.hpp>
#include <boost/beast/core.hpp>
#include <boost/beast/http.hpp>

/**
 * @brief Runs a ControlSession over the WebSocket that @p upgrade asks for,
 * until either side hangs up.
 * @param own What @p stream runs on. Nothing else may be running it.
 */
void serveControl(
    boost::asio::io_context &own, boost::beast::tcp_stream &stream,
    const boost::beast::http::request<boost::beast::http::empty_body> &upgrade,
    TranscodeStore &store);
