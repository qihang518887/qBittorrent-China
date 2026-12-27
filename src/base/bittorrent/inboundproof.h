// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <algorithm>
#include <mutex>
#include <utility>
#include <vector>

#include <libtorrent/alert_types.hpp>
#include <libtorrent/extensions.hpp>
#include <libtorrent/peer_connection_handle.hpp>

#include <QByteArray>
#include <QByteArrayView>

namespace BitTorrent
{
    // Observe only. The random info hash is never added, announced or looked up on DHT.
    class InboundProof final : public lt::plugin
    {
    public:
        void arm(const QByteArray &nonce, const int port)
        {
            const std::lock_guard lock {m_mutex};
            m_expected = QByteArrayLiteral("QBT!") + QByteArray::fromHex(nonce);
            m_listener = port;
            m_arrivals.clear();
            m_seen = false;
        }

        bool consume()
        {
            const std::lock_guard lock {m_mutex};
            m_expected.clear();
            m_arrivals.clear();
            return std::exchange(m_seen, false);
        }

    private:
        lt::feature_flags_t implemented_features() override
        {
            return alert_feature | unknown_torrent_feature;
        }

        void on_alert(const lt::alert *alert) override
        {
            const auto *incoming = lt::alert_cast<lt::incoming_connection_alert>(alert);
            if (!incoming || (incoming->socket_type != lt::socket_type_t::tcp))
                return;
            const std::lock_guard lock {m_mutex};
            if (!m_expected.isEmpty() && (m_arrivals.size() < 64))
                m_arrivals.push_back(incoming->endpoint);
        }

        bool on_unknown_torrent(const lt::info_hash_t &hash, const lt::peer_connection_handle &peer,
            lt::add_torrent_params &) override
        {
            const std::lock_guard lock {m_mutex};
            if ((m_expected.size() == 20) && hash.has_v1() && (QByteArrayView(hash.v1.data(), 20) == m_expected)
                && !peer.is_outgoing() && (peer.local_endpoint().port() == m_listener)
                && peer.local_endpoint().address().is_v4() && peer.local_endpoint().address().is_loopback()
                && (std::find(m_arrivals.begin(), m_arrivals.end(), peer.remote()) != m_arrivals.end()))
            {
                m_seen = true;
            }
            return false;
        }

        std::mutex m_mutex;
        QByteArray m_expected;
        int m_listener = 0;
        bool m_seen = false;
        std::vector<lt::tcp::endpoint> m_arrivals;
    };
}
