// SPDX-License-Identifier: GPL-2.0-or-later
#include "loopbackstun.h"

#include <utility>

#include <QHostAddress>
#include <QNetworkProxy>
#include <QRandomGenerator>
#include <QtEndian>

using namespace BitTorrent;

LoopbackStun::LoopbackStun(QObject *parent, Guard guard, Callback callback)
    : QObject(parent)
    , m_guard {std::move(guard)}
    , m_callback {std::move(callback)}
{
    m_timeout.setSingleShot(true);
    connect(&m_timeout, &QTimer::timeout, this, [this] { finish({}); });
    connect(&m_socket, &QTcpSocket::connected, this, [this]
    {
        if (!m_guard() || (m_socket.write(m_request) != m_request.size()))
            finish({});
    });
    connect(&m_socket, &QTcpSocket::errorOccurred, this, [this](const QAbstractSocket::SocketError error)
    {
        if (error != QAbstractSocket::RemoteHostClosedError)
            finish({});
    });
    connect(&m_socket, &QTcpSocket::readyRead, this, [this]
    {
        m_response += m_socket.readAll();
        if ((m_response.size() > 65552) || !m_guard())
            finish({});
    });
    connect(&m_socket, &QTcpSocket::disconnected, this, [this]
    {
        // Wait for remote EOF so the next heartbeat can bind the same source port.
        if (m_callback)
            finish(Stun::parseBinding({m_response.constData(), static_cast<std::size_t>(m_response.size())}, {m_request.constData() + 8, 12}));
    });
}

LoopbackStun::~LoopbackStun()
{
    m_socket.disconnect(this);
    m_socket.abort();
}

void LoopbackStun::start(const quint16 sourcePort, const quint16 serverPort, const int timeoutMs)
{
    if (!m_callback || !m_request.isEmpty())
        return;

    if (!sourcePort || !serverPort || (sourcePort == serverPort) || (timeoutMs <= 0) || !m_guard())
    {
        finish({});
        return;
    }
    m_request = QByteArray::fromHex("000100002112a442");
    m_request.resize(20);
    for (int i = 8; i < 20; i += 4)
        qToBigEndian(QRandomGenerator::system()->generate(), m_request.data() + i);

    m_socket.setProxy(QNetworkProxy::NoProxy);
    m_socket.setReadBufferSize(65553);
    if (!m_socket.bind(QHostAddress::LocalHost, sourcePort, QAbstractSocket::DontShareAddress))
    {
        finish({});
        return;
    }
    m_timeout.start(timeoutMs);
    m_socket.connectToHost(QHostAddress::LocalHost, serverPort);
}

void LoopbackStun::finish(Result result)
{
    auto callback = std::exchange(m_callback, {});
    if (!callback)
        return;
    m_timeout.stop();
    m_socket.abort();
    callback(m_guard() ? result : std::nullopt);
}
