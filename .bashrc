#
# ~/.bashrc
#

# If not running interactively, don't do anything
[[ $- != *i* ]] && return

alias ls='ls --color=auto'
PS1='[\u@\h \W]\$ '

export PATH=$PATH:/home/matthias/.local/bin/

# do not export the JIRA token here!! This is commited to a public git repo.
# if we use this, just call an extra script that defines the jira token
# get it using https://id.atlassian.com/manage-profile/security/api-tokens
