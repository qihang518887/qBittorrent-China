// SPDX-License-Identifier: GPL-2.0-or-later
#ifdef _WIN32
#include <memory>
#include <string>

#include <libtorrent/session.hpp>
#include <libtorrent/session_params.hpp>
#include <libtorrent/settings_pack.hpp>
#endif

#include <QHostAddress>
#include <QNetworkProxy>
#include <QTcpServer>
#include <QTest>

#include "base/bittorrent/gatewaymapping.h"
#include "base/bittorrent/loopbackstun.h"

using namespace BitTorrent;

class TestLoopbackStun final : public QObject
{
    Q_OBJECT

private slots:
    void testGatewayDescription()
    {
        const QUrl root {QStringLiteral("http://10.100.0.1:5000/igd/root.xml")};
        const QByteArray xml = QByteArrayLiteral("<root><device><serviceList><service>"
            "<controlURL>../upnp/wan</controlURL><serviceType>urn:schemas-upnp-org:service:WANIPConnection:2</serviceType>"
            "</service></serviceList></device></root>");
        const auto found = GatewayMapping::findControl(xml, root);
        QCOMPARE(found.url, QUrl(QStringLiteral("http://10.100.0.1:5000/upnp/wan")));
        QCOMPARE(found.service, QByteArrayLiteral("urn:schemas-upnp-org:service:WANIPConnection:2"));
        QVERIFY(GatewayMapping::findControl(QByteArray(xml).replace("../upnp/wan", "http://10.100.0.2/control"), root).url.isEmpty());
        QVERIFY(GatewayMapping::findControl(QByteArray(xml).replace("WANIPConnection:2", "WANCommonInterfaceConfig:1"), root).url.isEmpty());
        QVERIFY(GatewayMapping::findControl(xml.chopped(1), root).url.isEmpty());
    }

    void testGatewayMapping()
    {
        const QByteArray xml = QByteArrayLiteral("<s:Envelope xmlns:s=\"http://schemas.xmlsoap.org/soap/envelope/\"><s:Body>"
            "<u:GetSpecificPortMappingEntryResponse xmlns:u=\"urn:schemas-upnp-org:service:WANIPConnection:1\">"
            "<NewInternalPort>18080</NewInternalPort><NewInternalClient>10.100.0.2</NewInternalClient>"
            "<NewEnabled>1</NewEnabled></u:GetSpecificPortMappingEntryResponse></s:Body></s:Envelope>");
        const QHostAddress client {QStringLiteral("10.100.0.2")};
        QVERIFY(GatewayMapping::matches(xml, client, 18080));
        QVERIFY(!GatewayMapping::matches(xml, client, 50000));
        QVERIFY(!GatewayMapping::matches(xml, QHostAddress::LocalHost, 18080));
        QVERIFY(!GatewayMapping::matches(QByteArray(xml).replace(">1<", ">0<"), client, 18080));
        QVERIFY(!GatewayMapping::matches(QByteArray(xml).replace("<NewEnabled>", "<NewEnabled>1</NewEnabled><NewEnabled>"), client, 18080));
        QVERIFY(!GatewayMapping::matches(QByteArray(xml).replace("GetSpecificPortMappingEntryResponse", "Fault"), client, 18080));
        QVERIFY(!GatewayMapping::matches(xml.chopped(1), client, 18080));
    }

    void testProbe_data()
    {
        QTest::addColumn<int>("mode");
        QTest::newRow("valid fragmented reply") << 0;
        QTest::newRow("wrong transaction") << 1;
        QTest::newRow("valid reply without EOF") << 2;
        QTest::newRow("truncated reply with EOF") << 7;
        QTest::newRow("incomplete reply timeout") << 8;
        QTest::newRow("guard withdrawn") << 3;
        QTest::newRow("guard denied") << 4;
        QTest::newRow("source busy") << 5;
#ifdef Q_OS_WIN
        QTest::newRow("shared libtorrent IPv4 listener") << 6;
#endif
    }

    void testProbe()
    {
        QFETCH(int, mode);
        QTcpServer server;
        QTcpServer reservation;
        server.setProxy(QNetworkProxy::NoProxy);
        reservation.setProxy(QNetworkProxy::NoProxy);
        QVERIFY(server.listen(QHostAddress::LocalHost));
        QVERIFY(reservation.listen(QHostAddress::LocalHost));
        const quint16 source = reservation.serverPort();
        if (mode != 5)
            reservation.close();
#ifdef Q_OS_WIN
        std::unique_ptr<lt::session> listener;
        if (mode == 6)
        {
            lt::session_params params;
            auto &settings = params.settings;
            settings.set_str(lt::settings_pack::listen_interfaces, "127.0.0.1:" + std::to_string(source));
            settings.set_str(lt::settings_pack::dht_bootstrap_nodes, "");
            settings.set_bool(lt::settings_pack::enable_dht, false);
            settings.set_bool(lt::settings_pack::enable_lsd, false);
            settings.set_bool(lt::settings_pack::enable_upnp, false);
            settings.set_bool(lt::settings_pack::enable_natpmp, false);
            settings.set_bool(lt::settings_pack::listen_system_port_fallback, false);
            settings.set_int(lt::settings_pack::max_retry_port_bind, 0);
            listener = std::make_unique<lt::session>(params);
            QTRY_COMPARE(listener->listen_port(), source);
        }
#endif
        bool allowed = (mode != 4);
        int callbacks = 0;
        LoopbackStun::Result result;
        LoopbackStun probe(nullptr, [&] { return allowed; }, [&](const LoopbackStun::Result value)
        {
            ++callbacks;
            result = value;
        });
        probe.start(source, server.serverPort(), (mode == 8) ? 1000 : 4000);
        if ((mode != 4) && (mode != 5))
        {
            QTRY_VERIFY(server.hasPendingConnections());
            QTcpSocket *peer = server.nextPendingConnection();
            QCOMPARE(peer->peerPort(), source);
            if (mode == 6)
            {
                QTcpSocket incoming;
                incoming.setProxy(QNetworkProxy::NoProxy);
                incoming.connectToHost(QHostAddress::LocalHost, source);
                QVERIFY(incoming.waitForConnected(2000));
            }
            QTRY_COMPARE(peer->bytesAvailable(), 20);
            const QByteArray request = peer->readAll();
            QCOMPARE(request.left(8), QByteArray::fromHex("000100002112a442"));
            QByteArray reply = QByteArray::fromHex("0101000c2112a442") + request.mid(8) + QByteArray::fromHex("0020000800019340ea12d543");
            if (mode == 1)
                reply[8] ^= 1;
            peer->write(reply.left(7));
            QTest::qWait(10);
            QCOMPARE(callbacks, 0);
            if (mode == 3)
                allowed = false;
            if ((mode == 7) || (mode == 8))
                reply.chop(1);
            peer->write(reply.mid(7));
            if ((mode != 2) && (mode != 8))
                peer->disconnectFromHost();
        }
        QTRY_COMPARE(callbacks, 1);
        QCOMPARE(result.has_value(), (mode == 0) || (mode == 2) || (mode == 6));
        if (result)
        {
            QCOMPARE(result->ip, 0xcb007101U);
            QCOMPARE(result->port, 45650);
            if ((mode == 2) || (mode == 6))
            {
                QTcpServer sink;
                sink.setProxy(QNetworkProxy::NoProxy);
                QVERIFY(sink.listen(QHostAddress::LocalHost));
                QTcpSocket next;
                next.setProxy(QNetworkProxy::NoProxy);
                QVERIFY(next.bind(QHostAddress::LocalHost, source, QAbstractSocket::ReuseAddressHint));
                next.connectToHost(QHostAddress::LocalHost, sink.serverPort());
                QTRY_VERIFY(sink.hasPendingConnections());
                QCOMPARE(sink.nextPendingConnection()->peerPort(), source);
            }
        }
        probe.start(source, server.serverPort());
        QTest::qWait(10);
        QCOMPARE(callbacks, 1);
        QVERIFY(!server.hasPendingConnections());
    }
};

QTEST_GUILESS_MAIN(TestLoopbackStun)
#include "testloopbackstun.moc"
