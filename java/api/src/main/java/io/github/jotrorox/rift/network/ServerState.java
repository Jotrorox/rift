package io.github.jotrorox.rift.network;

/** The backend availability reported by the proxy. */
public enum ServerState {
    /** Up and accepting players. */
    RUNNING,
    /**
     * Up and keeping its players, but accepting no new ones: an operator drains it, or the server
     * asked for it itself.
     */
    DRAINING,
    OFFLINE,
    /** A state this version of the API does not know; treat the server as not accepting players. */
    UNKNOWN
}
