// SPDX-License-Identifier: GPL-2.0-or-later
#include <cassert>

#include "base/bittorrent/mappedpeeractivity.h"

int main()
{
    using Activity = BitTorrent::MappedPeerActivity;
    Activity monitor {0x0a640002, 50000};
    Activity::Flow peer {0x0a640002, 50000, 0x0ad20004, 45563, true, 3, 1};
    auto sample = [&](const Activity::Flow &flow)
    {
        monitor.observe(flow);
        return monitor.finishSample();
    };
    assert(!sample(peer));
    assert(!sample(peer));
    ++peer.uploaded;
    assert(sample(peer));
    ++peer.downloaded;
    assert(sample(peer));
    peer.downloaded = 0;
    ++peer.uploaded;
    assert(!sample(peer));
    assert(!monitor.finishSample());
    ++peer.uploaded;
    assert(!sample(peer));
    for (int i = 0; i < 4; ++i)
    {
        auto other = peer;
        if (i == 0) other.localPort = 18080;
        if (i == 1) ++other.localIp;
        if (i == 2) other.incomingIPv4TCP = false;
        if (i == 3) ++other.remotePort;
        ++other.downloaded;
        assert(!sample(other));
        if (i != 3)
        {
            ++other.downloaded;
            assert(!sample(other));
        }
        assert(!sample(peer));
    }
}
